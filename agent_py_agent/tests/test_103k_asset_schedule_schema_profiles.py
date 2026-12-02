"""W4 合同测试：scripts、workflows、schedule 紧凑展示 Profile、共享条件约束权威与完整详情源。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.descriptor import REQUIRED_DEFINITION_KEYS
from agent_py_agent.agent.backends.openai_chat import _openai_tools_from_native
from agent_py_agent.agent.backends.tool_schema import tool_model_spec_to_anthropic_tool
from agent_py_agent.agent.capability.package_resources import package_resource_reference_schema
from agent_py_agent.agent.contracts.tool_input_schema import EXCLUSIVE_ARGUMENT_GROUPS_KEY
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.scheduler.delivery_policy import DELIVERY_SCHEMA
from agent_py_agent.agent.scheduler.event_source_tool import EVENT_SOURCE_INPUT_SCHEMA
from agent_py_agent.agent.scheduler.execution_policy import (
    EXECUTION_SCHEMA,
    EXECUTION_TARGET_SCHEMA,
    PRECHECK_SCHEMA,
)
from agent_py_agent.agent.scheduler.postcheck import POSTCHECK_SCHEMA
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.rules import RULES_SCHEMA
from agent_py_agent.agent.scheduler.tool import (
    _ACTIONS as SCHEDULE_ACTIONS,
)
from agent_py_agent.agent.scheduler.tool import (
    _MUTATING_EXISTING_ACTIONS as SCHEDULE_MUTATING_EXISTING_ACTIONS,
)
from agent_py_agent.agent.scheduler.tool import (
    _SCHEDULE_DETAIL_SUBTREES,
    ScheduleTool,
    build_schedule_presentation_schema,
    build_schedule_tool_model_spec,
    schedule_conditional_constraints,
)
from agent_py_agent.agent.tooling.input_schema import (
    canonicalize_tool_input_schema,
    clone_json_value,
    validate_tool_input,
)
from agent_py_agent.agent.tooling.registry import _prune_schema_for_actions
from agent_py_agent.agent.tooling.scripts_tool import (
    ScriptsTool,
    asset_action_conditional_constraints,
    asset_action_conditional_requirements,
    build_scripts_presentation_schema,
)
from agent_py_agent.agent.tooling.workflows_tool import (
    WorkflowsTool,
    build_workflows_presentation_schema,
)
from agent_py_agent.agent.workflows.business_scope import (
    WORKFLOW_ACTION_FIELDS,
    WORKFLOW_NO_CAS_ACTIONS,
    WORKFLOW_READ_ACTIONS,
)


def _resolve_json_pointer(doc: dict[str, Any], pointer: str) -> Any:
    if pointer in ("", "/"):
        return doc
    assert pointer.startswith("/"), f"invalid JSON pointer: {pointer!r}"
    cur: Any = doc
    for raw_part in pointer[1:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        assert isinstance(cur, dict) and part in cur, f"pointer {pointer} missing segment {part}"
        cur = cur[part]
    return cur


def _schedule_agent(tmp_path: Path) -> SimpleNamespace:
    store = ConversationStore(tmp_path / "conversation")
    store.threads.write(ConversationThread(thread_id="thread-w4", canonical_user_id="user-w4"))
    repository = SchedulerRepository(
        tmp_path / "scheduler",
        owner_provider="local",
        owner_kind="main",
        owner_id="user-w4",
        default_timezone="Asia/Shanghai",
    )
    return SimpleNamespace(
        scheduler_repository=repository,
        config=SimpleNamespace(timezone="Asia/Shanghai"),
        home_paths=SimpleNamespace(
            owner_id="user-w4",
            owner_home_dir=tmp_path,
            owner_provider="local",
            owner_kind="main",
            root=tmp_path,
        ),
        _current_run_params=RunParams(
            request_id="req-w4",
            task_id="task-w4",
            task_attributes={"conversation_thread_id": "thread-w4", "conversation_task_id": "task-w4"},
        ),
        current_skill_snapshot=lambda: SimpleNamespace(resolve_reference=lambda _ref: None),
        conversation_store=store,
    )


def _wire_tokens(spec: Any, presentation_schema: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    canonicalize_tool_input_schema(presentation_schema)
    pres_spec = replace(spec, input_schema=presentation_schema, schema_hash="")
    full_ant = tool_model_spec_to_anthropic_tool(spec)
    comp_ant = tool_model_spec_to_anthropic_tool(pres_spec)
    full_oai = _openai_tools_from_native([full_ant])[0]
    comp_oai = _openai_tools_from_native([comp_ant])[0]
    return (
        {"full": estimate_tokens(full_ant), "compact": estimate_tokens(comp_ant)},
        {"full": estimate_tokens(full_oai), "compact": estimate_tokens(comp_oai)},
    )


def test_scripts_profile_and_action_details_preserve_contract(tmp_path: Path) -> None:
    tool = ScriptsTool(tmp_path / "owner_scripts")
    spec = tool.model_spec
    canonical = spec.input_schema
    presentation = build_scripts_presentation_schema(canonical)

    assert presentation["properties"]["action"]["enum"] == canonical["properties"]["action"]["enum"]
    assert len(presentation["properties"]["action"]["enum"]) == 13
    assert set(presentation["properties"]) == set(canonical["properties"])
    assert presentation["required"] == canonical["required"]
    assert presentation["additionalProperties"] == canonical["additionalProperties"]

    for field in (
        "expected_revision",
        "version",
        "from_version",
        "to_version",
        "limit",
        "draft_id",
        "script_id",
        "code",
        "entrypoint",
        "interpreter",
        "source_id",
        "scope_key",
        "inputs",
        "timeout_seconds",
        "credential_ref",
    ):
        for attr in ("type", "minimum", "maximum", "exclusiveMinimum", "minLength", "maxLength", "pattern"):
            if attr in canonical["properties"][field]:
                assert presentation["properties"][field][attr] == canonical["properties"][field][attr]

    assert "run" in presentation["properties"]["credential_ref"]["description"].lower()
    desc_skel = presentation["properties"]["descriptor"]
    assert desc_skel["type"] == "object"
    assert desc_skel["additionalProperties"] is True
    assert set(desc_skel["required"]) == set(REQUIRED_DEFINITION_KEYS)
    assert "/properties/descriptor" in desc_skel["description"]

    # Presentation schema must accept every valid canonical payload and hints example.
    for ex in spec.hints.examples:
        parsed = json.loads(ex)
        assert validate_tool_input(parsed, canonical).ok
        assert validate_tool_input(parsed, presentation).ok

    # Direct register + run without detail lookup, and run-only credential_ref check.
    bad_cred = tool.execute({"action": "register", "script_id": "s1", "credential_ref": "cred_" + "a" * 32,
                             "code": "print('{}')", "descriptor": {"name": "n", "access_targets": [],
                             "data_sources": [], "credential_refs": [], "io_contract": {}}})
    assert not bad_cred.ok and bad_cred.error_code == "TOOL_INVALID_ARGUMENTS"
    assert bad_cred.effect_outcome == "not_started"

    bad_kind = tool.execute({"action": "register", "script_id": "s1", "code": "print('{}')",
                             "descriptor": {"name": "n", "kind": "workflow", "access_targets": [],
                             "data_sources": [], "credential_refs": [], "io_contract": {}}})
    assert not bad_kind.ok and bad_kind.error_code == "TOOL_INVALID_ARGUMENTS"
    assert bad_kind.effect_outcome == "not_started"

    reg = tool.execute({"action": "register", "script_id": "s1",
                        "code": 'import json; print(json.dumps({"ok_val": 7}))',
                        "descriptor": {"name": "示例脚本", "access_targets": [],
                                       "data_sources": [], "credential_refs": [],
                                       "io_contract": {"inputs": [], "outputs": ["ok_val"]}}})
    assert reg.ok, reg.output
    run_res = tool.execute({"action": "run", "script_id": "s1", "inputs": {}})
    assert run_res.ok and json.loads(run_res.output)["output_data"] == {"ok_val": 7}

    ant, oai = _wire_tokens(spec, presentation)
    assert 0 < ant["compact"] < ant["full"] and ant["compact"] / ant["full"] <= 0.25
    assert 0 < oai["compact"] < oai["full"] and oai["compact"] / oai["full"] <= 0.25

    if getattr(spec, "presentation_input_schema", None) is not None:
        from agent_py_agent.agent.backends.tool_schema import tool_model_spec_to_input_schema
        from agent_py_agent.agent.tooling.schema_presentation import model_input_schema

        expected_full_wire = tool_model_spec_to_input_schema(spec, catalog_mode="full", presentation_supported=False)
        full_wire = model_input_schema(spec, catalog_mode="full", presentation_supported=True)
        assert full_wire == expected_full_wire
        assert full_wire["properties"]["descriptor"] == spec.input_schema["properties"]["descriptor"]
        assert full_wire["properties"]["descriptor"]["additionalProperties"] is False
        assert model_input_schema(spec, catalog_mode="compact", presentation_supported=False) == expected_full_wire
        compact_wire = model_input_schema(spec, catalog_mode="compact", presentation_supported=True)
        assert compact_wire["properties"]["descriptor"]["additionalProperties"] is True


def test_workflows_profile_local_and_business_actions_preserve_contract(tmp_path: Path) -> None:
    tool = WorkflowsTool(tmp_path / "owner_wf")
    spec = tool.model_spec
    canonical = spec.input_schema
    presentation = build_workflows_presentation_schema(canonical)

    local_actions = [a for a in WorkflowsTool.ACTIONS if "." not in a]
    business_actions = [a for a in WorkflowsTool.ACTIONS if "." in a]
    assert len(local_actions) == 17
    assert set(business_actions) == set(WORKFLOW_ACTION_FIELDS)
    assert presentation["properties"]["action"]["enum"] == canonical["properties"]["action"]["enum"]
    assert set(presentation["properties"]) == set(canonical["properties"])
    assert presentation["required"] == canonical["required"]
    assert presentation["additionalProperties"] == canonical["additionalProperties"]

    act_desc = presentation["properties"]["action"]["description"]
    assert "workflow_id" in act_desc and "workflow_ref" in act_desc
    assert "/properties/definition" in presentation["properties"]["definition"]["description"]
    assert "/properties/source_ref" in presentation["properties"]["source_ref"]["description"]

    for ex in spec.hints.examples:
        parsed = json.loads(ex)
        assert validate_tool_input(parsed, canonical).ok
        assert validate_tool_input(parsed, presentation).ok

    # Dotted business request pre-flight validation stays intact.
    bad_biz = tool.validate_invocation({"action": "workflows.create", "definition": {}}, None)
    assert bad_biz is not None and not bad_biz.ok and bad_biz.effect_outcome == "not_started"
    valid_biz = tool.validate_invocation(
        {
            "action": "workflows.create",
            "idempotency_key": "idem-key-12345678",
            "definition": {
                "descriptor": {"name": "业务流", "access_targets": [], "data_sources": [],
                               "credential_refs": [], "io_contract": {}},
                "steps": [],
            },
        },
        None,
    )
    assert valid_biz is None

    # Direct local save/get/list works without any detail lookup.
    saved = tool.execute({
        "action": "save",
        "workflow_id": "wf_local",
        "definition": {
            "descriptor": {"name": "本地流", "access_targets": [], "data_sources": [],
                           "credential_refs": [], "io_contract": {}},
            "steps": [],
        },
    })
    assert saved.ok, saved.output
    listed = tool.execute({"action": "list"})
    assert listed.ok and len(json.loads(listed.output)["workflows"]) == 1

    ant, oai = _wire_tokens(spec, presentation)
    assert 0 < ant["compact"] < ant["full"] and ant["compact"] / ant["full"] <= 0.25
    assert 0 < oai["compact"] < oai["full"] and oai["compact"] / oai["full"] <= 0.25


def test_schedule_all_actions_and_aliases_preserve_contract(tmp_path: Path) -> None:
    agent = _schedule_agent(tmp_path)
    tool = ScheduleTool(agent)
    spec = tool.model_spec
    canonical = spec.input_schema
    presentation = build_schedule_presentation_schema(canonical)

    assert tuple(presentation["properties"]["action"]["enum"]) == SCHEDULE_ACTIONS
    assert len(SCHEDULE_ACTIONS) == 16
    assert set(presentation["properties"]) == set(canonical["properties"])
    assert presentation["required"] == canonical["required"]
    assert presentation["additionalProperties"] == canonical["additionalProperties"]

    # Deferred subtrees keep base JSON types, open additionalProperties, and detail pointers.
    for subtree in _SCHEDULE_DETAIL_SUBTREES:
        node = presentation["properties"][subtree]
        assert f"/properties/{subtree}" in node["description"]
        if subtree == "rules":
            assert node["type"] == "array" and node["minItems"] == 1
            assert node["items"]["additionalProperties"] is True
        else:
            assert node["additionalProperties"] is True

    # Primitive timing descriptions & constraints preserved.
    assert "absolute ISO-8601" in presentation["properties"]["at"]["description"]
    assert "resolved absolute instant" in presentation["properties"]["after_seconds"]["description"]
    assert presentation["properties"]["after_seconds"]["minimum"] == 1
    assert presentation["properties"]["every_seconds"]["minimum"] == 60
    assert presentation["properties"]["notify_mode"]["enum"] == ["origin", "local", "none"]

    for ex in spec.hints.examples:
        parsed = json.loads(ex)
        assert validate_tool_input(parsed, canonical).ok
        assert validate_tool_input(parsed, presentation).ok

    # delivery_targets, list, status do NOT require job_id.
    for no_job_action in ("delivery_targets", "list", "status"):
        res = tool.execute({"action": no_job_action})
        assert res.ok, f"{no_job_action} failed: {res.output}"

    # Create with delivery_policy alias; update_delivery alias consistency & conflict checks.
    created = tool.execute({
        "action": "create",
        "name": "别名测试",
        "prompt": "执行检查",
        "schedule_kind": "every",
        "every_seconds": 120,
        "delivery_policy": {"mode": "local"},
    })
    assert created.ok, created.output
    job = json.loads(created.output)["job"]
    assert job["delivery"]["mode"] == "local"

    conflict = tool.execute({
        "action": "update_delivery",
        "job_id": job["job_id"],
        "expected_version": job["version"],
        "delivery": {"mode": "local"},
        "notify_mode": "origin",
    })
    assert not conflict.ok and conflict.error_code == "SCHEDULER_INVALID_SCHEDULE"
    assert conflict.effect_outcome == "not_started"

    # metadata_only rejected on create, allowed on get/list/history/status.
    meta_bad = tool.execute({"action": "create", "metadata_only": True})
    assert not meta_bad.ok and meta_bad.error_code == "TOOL_INVALID_ARGUMENTS"
    meta_get = tool.execute({"action": "get", "job_id": job["job_id"], "metadata_only": True})
    assert meta_get.ok and "别名测试" not in meta_get.output

    ant, oai = _wire_tokens(spec, presentation)
    assert 0 < ant["compact"] < ant["full"] and ant["compact"] / ant["full"] <= 0.25
    assert 0 < oai["compact"] < oai["full"] and oai["compact"] / oai["full"] <= 0.25


def test_conditional_required_rules_share_validation_authority(tmp_path: Path) -> None:
    scripts_tool = ScriptsTool(tmp_path / "s_home")
    workflows_tool = WorkflowsTool(tmp_path / "w_home")
    schedule_tool = ScheduleTool(_schedule_agent(tmp_path / "sch"))

    # Scripts: helper matches _validate rejection envelope 1:1 for every action.
    for action in scripts_tool.model_spec.input_schema["properties"]["action"]["enum"]:
        expected_req = asset_action_conditional_requirements("scripts", action)
        if expected_req:
            outcome = scripts_tool.validate_invocation({"action": action}, None)
            assert outcome is not None and not outcome.ok
            assert outcome.result_envelope["required"] == expected_req

    # Workflows: local actions + save source_ref branch + dotted business actions.
    wf_actions = workflows_tool.model_spec.input_schema["properties"]["action"]["enum"]
    for action in wf_actions:
        expected_req = asset_action_conditional_requirements("workflows", action)
        if action in WORKFLOW_ACTION_FIELDS:
            req_fields, _ = WORKFLOW_ACTION_FIELDS[action]
            assert expected_req[:len(req_fields)] == list(req_fields)
            assert ("idempotency_key" in expected_req) == (action not in WORKFLOW_READ_ACTIONS)
            assert ("expected_revision" in expected_req) == (action not in WORKFLOW_NO_CAS_ACTIONS)
        elif action == "save":
            # Schema oneOf requires workflow_id + (definition XOR source_ref); _validate preserves source_ref branch selection.
            missing_def = workflows_tool.validate_invocation(
                {
                    "action": "save",
                    "workflow_id": None,
                    "definition": {
                        "descriptor": {"name": "x", "access_targets": [], "data_sources": [],
                                       "credential_refs": [], "io_contract": {}},
                        "steps": [],
                    },
                },
                None,
            )
            assert missing_def is not None and not missing_def.ok
            assert missing_def.result_envelope["required"] == expected_req
            missing_src = workflows_tool.validate_invocation(
                {
                    "action": "save",
                    "workflow_id": None,
                    "source_ref": {
                        "kind": "capability_package",
                        "stable_id": "pkg",
                        "name": "pkg",
                        "source": "capability_package",
                        "content_sha256": "a" * 64,
                        "package_id": "pkg",
                        "activation_id": "b" * 64,
                        "resource_path": "templates/a.json",
                        "resource_sha256": "c" * 64,
                    },
                },
                None,
            )
            assert missing_src is not None and not missing_src.ok
            assert missing_src.result_envelope["required"] == ["workflow_id", "source_ref"]
        elif expected_req:
            outcome = workflows_tool.validate_invocation({"action": action}, None)
            assert outcome is not None and not outcome.ok
            assert outcome.result_envelope["required"] == expected_req

    assert asset_action_conditional_requirements("workflows", "save", {"action": "save"}) == ["workflow_id", "definition"]
    assert asset_action_conditional_requirements(
        "workflows", "save", {"action": "save", "source_ref": {"kind": "capability_package"}}
    ) == ["workflow_id", "source_ref"]

    wf_constraints = asset_action_conditional_constraints(workflows_tool.model_spec, action="save")
    save_alts = wf_constraints["by_action"]["save"]["required_alternatives"]
    assert save_alts == [
        {"when": "using_definition", "required": ["workflow_id", "definition"]},
        {"when": "using_source_ref", "required": ["workflow_id", "source_ref"]},
    ]

    # Schedule constraints derived from live constants without universal job_id hallucination.
    sch_constraints = schedule_conditional_constraints(schedule_tool.model_spec)
    for no_id_action in ("list", "status", "delivery_targets"):
        assert sch_constraints["by_action"][no_id_action]["required"] == []
    for mut_action in SCHEDULE_MUTATING_EXISTING_ACTIONS:
        assert sch_constraints["by_action"][mut_action]["required"] == ["job_id", "expected_version"]
    assert "prompt" not in sch_constraints["by_action"]["update_delivery"]["allowed_fields"]

    # Unknown actions must fail explicitly rather than falling back.
    for tool_obj in (scripts_tool, workflows_tool, schedule_tool):
        with pytest.raises(ValueError, match="unknown action"):
            tool_obj.schema_detail_source(action="nonexistent_action_xyz")


def test_workflow_definition_source_ref_and_extensions_preserved(tmp_path: Path) -> None:
    tool = WorkflowsTool(tmp_path / "wf_ext")
    canonical = tool.model_spec.input_schema
    presentation = build_workflows_presentation_schema(canonical)

    expected_src = package_resource_reference_schema()
    pres_src = presentation["properties"]["source_ref"]
    assert set(pres_src["properties"]) == set(expected_src["properties"])
    assert pres_src["required"] == expected_src["required"]
    assert pres_src["additionalProperties"] is False
    assert presentation.get(EXCLUSIVE_ARGUMENT_GROUPS_KEY) == [["definition", "source_ref"]]
    assert presentation["oneOf"] == canonical["oneOf"]

    # Both definition & source_ref -> rejected by canonical AND presentation.
    both = {
        "action": "save",
        "workflow_id": "wf_both",
        "definition": {
            "descriptor": {"name": "x", "access_targets": [], "data_sources": [],
                           "credential_refs": [], "io_contract": {}},
            "steps": [],
        },
        "source_ref": {
            "kind": "capability_package",
            "stable_id": "pkg",
            "name": "pkg",
            "source": "capability_package",
            "content_sha256": "a" * 64,
            "package_id": "pkg",
            "activation_id": "b" * 64,
            "resource_path": "templates/a.json",
            "resource_sha256": "c" * 64,
        },
    }
    assert not validate_tool_input(both, canonical).ok
    assert not validate_tool_input(both, presentation).ok
    assert not tool.execute(both).ok

    # source_ref on non-save action -> WORKFLOW_TEMPLATE_SAVE_ONLY.
    wrong_action = tool.execute({"action": "draft", "workflow_id": "wf_d", "source_ref": both["source_ref"]})
    assert not wrong_action.ok and wrong_action.result_envelope["error_code"] == "WORKFLOW_TEMPLATE_SAVE_ONLY"
    assert wrong_action.effect_outcome == "not_started"

    # Native extension fields (AssetDescriptor scope_layer/metadata + step.config) remain accepted.
    with_ext = {
        "action": "save",
        "workflow_id": "wf_ext_ok",
        "definition": {
            "descriptor": {
                "name": "扩展定义",
                "scope_layer": "owner",
                "access_targets": [],
                "data_sources": [],
                "credential_refs": [],
                "io_contract": {},
                "metadata": {"custom_descriptor_extension": {"tag": "v1"}},
            },
            "steps": [
                {"step_id": "s1", "name": "步骤1", "mode": "condition", "config": {"expression": "1 == 1", "custom_cfg": True}}
            ],
        },
    }
    assert presentation["properties"]["definition"]["additionalProperties"] is True
    assert presentation["properties"]["definition"]["properties"]["descriptor"]["additionalProperties"] is True
    assert validate_tool_input(with_ext, canonical).ok
    assert validate_tool_input(with_ext, presentation).ok
    saved = tool.execute(with_ext)
    assert saved.ok, saved.output
    saved_data = json.loads(saved.output)
    assert saved_data["descriptor"]["metadata"]["custom_descriptor_extension"] == {"tag": "v1"}
    assert saved_data["steps"][0]["config"]["custom_cfg"] is True


def test_nested_invalid_inputs_fail_before_files_or_jobs_created(tmp_path: Path) -> None:
    scripts_home = tmp_path / "scripts_owner"
    s_tool = ScriptsTool(scripts_home)
    bad_script = s_tool.execute({
        "action": "register",
        "script_id": "bad_s",
        "code": "print('{}')",
        "descriptor": {
            "name": "坏脚本",
            "access_targets": "not-an-array",
            "data_sources": [],
            "credential_refs": [],
            "io_contract": {},
        },
    })
    assert not bad_script.ok and bad_script.effect_outcome == "not_started"
    assert not (scripts_home / "scripts").exists()

    wf_home = tmp_path / "wf_owner"
    w_tool = WorkflowsTool(wf_home)
    bad_wf = w_tool.execute({
        "action": "save",
        "workflow_id": "bad_w",
        "definition": {
            "descriptor": {
                "name": "坏工作流",
                "access_targets": [],
                "data_sources": [],
                "credential_refs": [],
                "io_contract": "not-an-object",
            },
            "steps": [],
        },
    })
    assert not bad_wf.ok and bad_wf.effect_outcome == "not_started"
    assert not (wf_home / "workflows").exists()

    sch_dir = tmp_path / "sch_owner"
    sch_agent = _schedule_agent(sch_dir)
    sch_tool = ScheduleTool(sch_agent)
    bad_sch = sch_tool.execute({
        "action": "create",
        "name": "坏规则",
        "rules": [
            {
                "id": "r1",
                "name": "规则1",
                "schedule": {"kind": "every", "every_seconds": 120},
                "use_llm": True,
                "prompt": "check",
                "depends_on": [],
                "condition": {"rule_id": "missing_dep", "op": "exists"},
            }
        ],
    })
    assert not bad_sch.ok and bad_sch.effect_outcome == "not_started"
    assert not sch_agent.scheduler_repository.store_path.exists()


def test_no_inplace_mutation_of_shared_schemas(tmp_path: Path) -> None:
    shared_snapshots = {
        "RULES_SCHEMA": json.dumps(RULES_SCHEMA, sort_keys=True, ensure_ascii=False),
        "DELIVERY_SCHEMA": json.dumps(DELIVERY_SCHEMA, sort_keys=True, ensure_ascii=False),
        "EXECUTION_SCHEMA": json.dumps(EXECUTION_SCHEMA, sort_keys=True, ensure_ascii=False),
        "EXECUTION_TARGET_SCHEMA": json.dumps(EXECUTION_TARGET_SCHEMA, sort_keys=True, ensure_ascii=False),
        "EVENT_SOURCE_INPUT_SCHEMA": json.dumps(EVENT_SOURCE_INPUT_SCHEMA, sort_keys=True, ensure_ascii=False),
        "PRECHECK_SCHEMA": json.dumps(PRECHECK_SCHEMA, sort_keys=True, ensure_ascii=False),
        "POSTCHECK_SCHEMA": json.dumps(POSTCHECK_SCHEMA, sort_keys=True, ensure_ascii=False),
    }

    s_tool = ScriptsTool(tmp_path / "s")
    w_tool = WorkflowsTool(tmp_path / "w")
    sch_tool = ScheduleTool(_schedule_agent(tmp_path / "sch"))

    s_hash_before = s_tool.model_spec.schema_hash
    w_hash_before = w_tool.model_spec.schema_hash
    sch_hash_before = sch_tool.model_spec.schema_hash
    s_raw_before = clone_json_value(s_tool.model_spec.input_schema)
    w_raw_before = clone_json_value(w_tool.model_spec.input_schema)
    sch_raw_before = clone_json_value(sch_tool.model_spec.input_schema)

    def worker(idx: int) -> None:
        ps = build_scripts_presentation_schema(s_tool.model_spec.input_schema)
        pw = build_workflows_presentation_schema(w_tool.model_spec.input_schema)
        pch = build_schedule_presentation_schema(sch_tool.model_spec.input_schema)
        ps["properties"]["extra_mutated"] = {"type": "string"}
        pw["properties"]["extra_mutated"] = {"type": "string"}
        pch["properties"]["extra_mutated"] = {"type": "string"}

        ds = s_tool.schema_detail_source(action="register")
        dw = w_tool.schema_detail_source(action="save")
        dch = sch_tool.schema_detail_source(action="create")
        ds.schema["properties"]["mutated"] = {"type": "integer"}
        dw.conditional_constraints["mutated"] = idx
        dch.schema["properties"]["rules"]["items"]["mutated"] = True

        tool_model_spec_to_anthropic_tool(s_tool.model_spec)
        tool_model_spec_to_anthropic_tool(w_tool.model_spec)
        tool_model_spec_to_anthropic_tool(sch_tool.model_spec)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(16)))

    assert json.dumps(RULES_SCHEMA, sort_keys=True, ensure_ascii=False) == shared_snapshots["RULES_SCHEMA"]
    assert json.dumps(DELIVERY_SCHEMA, sort_keys=True, ensure_ascii=False) == shared_snapshots["DELIVERY_SCHEMA"]
    assert json.dumps(EXECUTION_SCHEMA, sort_keys=True, ensure_ascii=False) == shared_snapshots["EXECUTION_SCHEMA"]
    assert json.dumps(EXECUTION_TARGET_SCHEMA, sort_keys=True, ensure_ascii=False) == shared_snapshots["EXECUTION_TARGET_SCHEMA"]
    assert json.dumps(EVENT_SOURCE_INPUT_SCHEMA, sort_keys=True, ensure_ascii=False) == shared_snapshots["EVENT_SOURCE_INPUT_SCHEMA"]
    assert json.dumps(PRECHECK_SCHEMA, sort_keys=True, ensure_ascii=False) == shared_snapshots["PRECHECK_SCHEMA"]
    assert json.dumps(POSTCHECK_SCHEMA, sort_keys=True, ensure_ascii=False) == shared_snapshots["POSTCHECK_SCHEMA"]

    assert s_tool.model_spec.schema_hash == s_hash_before and s_tool.model_spec.input_schema == s_raw_before
    assert w_tool.model_spec.schema_hash == w_hash_before and w_tool.model_spec.input_schema == w_raw_before
    assert sch_tool.model_spec.schema_hash == sch_hash_before and sch_tool.model_spec.input_schema == sch_raw_before
    s_tool.model_spec.assert_schema_hash()
    w_tool.model_spec.assert_schema_hash()
    sch_tool.model_spec.assert_schema_hash()


def test_descriptor_definition_and_schedule_detail_pages_are_complete(tmp_path: Path) -> None:
    s_home = tmp_path / "detail_scripts"
    w_home = tmp_path / "detail_workflows"
    sch_home = tmp_path / "detail_schedule"

    s_tool = ScriptsTool(s_home)
    w_tool = WorkflowsTool(w_home)
    sch_agent = _schedule_agent(sch_home)
    sch_tool = ScheduleTool(sch_agent)

    # Calling schema_detail_source must not create asset dirs or touch scheduler repo.
    s_src = s_tool.schema_detail_source(action="register")
    w_src = w_tool.schema_detail_source(action="save")
    sch_src = sch_tool.schema_detail_source(action="create")

    assert not (s_home / "scripts").exists()
    assert not (w_home / "workflows").exists()
    assert not sch_agent.scheduler_repository.store_path.exists()

    assert s_src.canonical_schema_hash == s_tool.model_spec.schema_hash
    assert w_src.canonical_schema_hash == w_tool.model_spec.schema_hash
    assert sch_src.canonical_schema_hash == sch_tool.model_spec.schema_hash
    assert s_src.detail_source_hash.startswith("sha256:")
    assert w_src.detail_source_hash.startswith("sha256:")
    assert sch_src.detail_source_hash.startswith("sha256:")

    # Different actions or narrowed specs yield distinct detail_source_hash.
    assert w_src.detail_source_hash != w_tool.schema_detail_source(action="run").detail_source_hash
    local_only_actions = frozenset(a for a in WorkflowsTool.ACTIONS if "." not in a)
    narrowed_wf_spec = replace(
        w_tool.model_spec,
        input_schema=_prune_schema_for_actions(w_tool.model_spec.input_schema, local_only_actions),
        schema_hash="",
    )
    assert (
        w_tool.schema_detail_source(action="save", model_spec=narrowed_wf_spec).detail_source_hash
        != w_src.detail_source_hash
    )
    with pytest.raises(ValueError, match="unknown action"):
        w_tool.schema_detail_source(action="workflows.create", model_spec=narrowed_wf_spec)

    # Exact pointers resolve complete nested schemas.
    desc_node = _resolve_json_pointer(s_src.schema, "/properties/descriptor")
    assert set(desc_node["required"]) == set(REQUIRED_DEFINITION_KEYS)
    assert desc_node["properties"]["kind"]["const"] == "script"
    assert desc_node["properties"]["io_contract"]["properties"]["outputs"]["items"]["type"] == "string"

    def_node = _resolve_json_pointer(w_src.schema, "/properties/definition")
    assert def_node["additionalProperties"] is True
    assert def_node["properties"]["descriptor"]["additionalProperties"] is True
    assert "subworkflow" in def_node["properties"]["steps"]["items"]["properties"]["mode"]["enum"]
    assert "inputs_map" in def_node["properties"]["steps"]["items"]["properties"]

    src_ref_node = _resolve_json_pointer(w_src.schema, "/properties/source_ref")
    assert src_ref_node["additionalProperties"] is False
    assert set(src_ref_node["required"]) == set(package_resource_reference_schema()["required"])

    for subtree in _SCHEDULE_DETAIL_SUBTREES:
        resolved = _resolve_json_pointer(sch_src.schema, f"/properties/{subtree}")
        assert isinstance(resolved, dict)
    rules_node = _resolve_json_pointer(sch_src.schema, "/properties/rules")
    assert "condition" in rules_node["items"]["properties"]
    assert "targets" in _resolve_json_pointer(sch_src.schema, "/properties/delivery")["properties"]
