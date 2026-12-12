"""冻结业务目录的纯合同回归；不把登记、DTO或模拟结果当作领域接线。"""
from __future__ import annotations

import hashlib
import importlib
import json
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.plugin_host.action_specs import (
    action_spec,
    action_specs,
    required_capabilities,
)
from agent_py_agent.agent.plugin_host.contracts import HostDomainPorts, decode_call
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.schemas import (
    canonical_json,
    closed,
    integer,
    text,
    validate_object,
)
from agent_py_agent.agent.plugin_manifest_host_v9 import (
    host_capabilities,
    validate_capabilities,
)
from agent_py_agent.agent.plugin_permissions.host_grants import (
    default_selection,
    validate_selection,
)


# 在实现前从冻结 JSON 和原143动作计算；测试不读取部署目录外的设计文件。
def digest(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def catalog():
    return importlib.import_module("agent_py_agent.agent.plugin_host.business_action_specs")


def wire(action, payload, *, key=None):
    value = {"schema": "plugin_host_call.v2", "action": action, "payload": payload}
    if key is not None:
        value["idempotency_key"] = key
    return canonical_json(value).encode()


def test_exact_vocabulary_and_no_grant_upgrade():
    business = {"business.read", "business.configure", "business.execute", "business.control",
                "business.observe", "business.govern", "business.approve"}
    old = {"read", "write", "chat.history", "chat", "threads.manage", "requests.cancel", "execute",
           "users.read", "users.manage", "act_as_user", "interactions.read", "interactions.respond",
           "tasks.read", "tasks.control", "goals.read", "goals.control", "memory.read", "artifacts.read",
           "assets.read", "assets.write", "datasources.read", "datasources.write", "recorder.control",
           "audit_group.read", "audit_group.invoke", "plugins.manage", "workflows.debug"}
    assert host_capabilities() == old | business
    for cap in business:
        assert validate_capabilities((cap,)) == (cap,)
        selection = default_selection((cap,))
        assert validate_selection(selection) == selection
    original = default_selection(("read", "write", "execute", "interactions.respond"))
    assert validate_selection(original) == original
    assert not business & set(original["approved_capabilities"])
    for bad in (("business.admin",), ("business.read", "business.read")):
        with pytest.raises(ValueError):
            validate_capabilities(bad)


# LLM: 锁住业务动作目录与Schema包除显式已批可选投影（含FLAG-7 B无上限unresolved_count/omitted_count）外的完整冻结摘要，禁止未授权schema漂移。
# 函数用途: 校验冻结的完整业务动作目录与Schema捆绑包摘要一致性。
def _normalize_compatible_schema_additions(api, schemas, definitions):
    """锁住合法新合同的完整形状后，还原旧视图核验原四个摘要，不忽略未知差额。"""
    step_warning = {'type': 'object',
     'properties': {'code': {'type': 'string', 'maxLength': 4096},
                    'contract_version': {'type': 'integer', 'enum': [1]},
                    'validation_error': {'type': 'string', 'maxLength': 4096},
                    'missing_keys': {'type': 'array',
                                     'items': {'type': 'string', 'maxLength': 512},
                                     'maxItems': 100},
                    'null_keys': {'type': 'array',
                                  'items': {'type': 'string', 'maxLength': 512},
                                  'maxItems': 100},
                    'executed_step_count': {'type': 'integer', 'minimum': 0},
                    'next_action': {'type': 'string', 'maxLength': 4096}},
     'required': ['code',
                  'contract_version',
                  'validation_error',
                  'missing_keys',
                  'null_keys',
                  'executed_step_count',
                  'next_action'],
     'additionalProperties': False}
    public_step = {'type': 'object',
     'properties': {'workflow_run_id': {'type': 'string'},
                    'workflow_id': {'type': 'string'},
                    'step_id': {'type': 'string'},
                    'name': {'type': 'string'},
                    'description': {'type': 'string'},
                    'status': {'enum': ['pending', 'running', 'succeeded', 'failed', 'skipped', 'paused_for_resume']},
                    'duration_ms': {'type': 'integer', 'minimum': 0},
                    'seq': {'type': 'integer', 'minimum': 0},
                    'next_step_ids': {'type': 'array', 'items': {'type': 'string'}}},
     'required': ['workflow_run_id',
                  'workflow_id',
                  'step_id',
                  'name',
                  'description',
                  'status',
                  'duration_ms',
                  'seq',
                  'next_step_ids'],
     'additionalProperties': False}
    for defs in (api["$defs"], schemas["$defs"], definitions):
        # scope.set 是输入命令，允许已绑定流程显式解除空间；持久 Scope 仍拒绝 spaces+空数组。
        command = defs.pop("ScopeSetCommand")
        assert command.pop("description") == "仅供 scope.set。对已绑定空间的流程传 scope_mode=spaces 和 space_ids=[] 会原子转为 unassigned。"
        expected_command = deepcopy(defs["Scope"])
        expected_command["oneOf"][1]["properties"]["space_ids"]["minItems"] = 0
        assert command == expected_command
        scope_items = defs["Scope"]["oneOf"][1]["properties"]["space_ids"]
        assert scope_items["items"] == {"$ref": "#/$defs/Id"}
        scope_items["items"] = deepcopy(defs["Id"])
        step = defs["WorkflowStepView"]
        assert "output_contract_warning" not in step["required"]
        assert step["properties"].pop("output_contract_warning") == step_warning
        assert defs.pop("PublicWorkflowStep") == public_step
        event = defs["PublicModelDisplayEvent"]
        assert not {"thread_id", "task_id"} & set(event["required"])
        assert event["properties"].pop("thread_id") == {"$ref": "#/$defs/Id"}
        assert event["properties"].pop("task_id") == {"$ref": "#/$defs/NullableId"}
        assert event["properties"]["kind"] == {"enum": ["assistant_completed", "system_message"]}
        event["properties"]["kind"] = {"const": "assistant_completed"}
        assert event["properties"]["payload"]["properties"].pop("workflow_step") == {
            "$ref": "#/$defs/PublicWorkflowStep"}
        assert event.pop("oneOf") == [
            {"properties": {"kind": {"const": "assistant_completed"}}},
            {"properties": {"kind": {"const": "system_message"}, "payload": {"required": ["workflow_step"]}},
             "required": ["thread_id", "task_id"]}]
    for index, row in enumerate(api["actions"]):
        if row["action"] == "workflows.scope.set":
            for params in (row["params_schema"], row["plugin_payload_schema"],
                           schemas["request_schema"]["oneOf"][index]["properties"]["params"]):
                assert params["properties"]["scope"] == {"$ref": "#/$defs/ScopeSetCommand"}
                params["properties"]["scope"] = {"$ref": "#/$defs/Scope"}
    for defs in (api["$defs"], schemas["$defs"], definitions):
        assert defs["Breakpoint"]["properties"]["step_id"] == {"$ref": "#/$defs/NullableId"}
        defs["Breakpoint"]["properties"]["step_id"] = {"$ref": "#/$defs/Id"}


def _normalize_observability_extensions(api, schemas, definitions):
    """可选展示不改旧required；精确锁住展示形状与更强内容授权标志，再比较原W0摘要。"""
    frozen = json.loads((Path(__file__).parent / "fixtures" / "business_schema_compatible_extensions.json").read_text())
    assert frozen["baseline_commit"] == "bdaa38c93"

    def remove_optional(result, additions):
        assert not set(additions) & set(result.get("required", []))
        for key, shape in additions.items():
            assert result["properties"].pop(key) == shape

    def space_result(result):
        remove_optional(result, frozen["spaces_create"])
        assert result["description"] == frozen["spaces_create_description"]["current"]
        result["description"] = frozen["spaces_create_description"]["legacy"]

    result_ref = {"type": "string", "minLength": 1, "maxLength": 512}
    display = {"type": "array", "maxItems": 100, "items": {"$ref": "#/$defs/PublicModelDisplayEvent"}}
    read_view = {
        "type": "object",
        "properties": {
            "generation": {"type": "integer", "minimum": 0},
            "applied_seq": {"type": "integer", "minimum": 0},
            "published_at": {"type": "number", "minimum": 0},
            "coverage": {"type": "string", "enum": [
                "complete", "partial", "expired", "unknown", "unavailable", "initializing", "stale",
            ]},
            "state": {"type": "string", "enum": ["ready", "stale", "initializing", "unavailable"]},
            "error": {"type": "string", "maxLength": 128},
        },
        "required": ["generation", "applied_seq", "published_at", "coverage", "state"],
        "additionalProperties": False,
    }
    roster_view = {"read_view": {"$ref": "#/$defs/ReadView"}}
    for defs in (api["$defs"], schemas["$defs"], definitions):
        space_result(defs["Result_spaces_create"])
        remove_optional(defs["MessageView"], frozen["message_execution_association"])
        remove_optional(defs["Result_messages_list"], {"display_events": display})
        remove_optional(defs["Result_executions_get"], {"lifecycle": frozen["execution_lifecycle"]})
        assert defs["Result_tool_calls_get"]["properties"]["result_ref"] == result_ref
        defs["Result_tool_calls_get"]["properties"]["result_ref"] = {"$ref": "#/$defs/Id"}
        tool = defs["ToolCallView"]
        assert tool["properties"]["result_ref"] == {"anyOf": [result_ref, {"type": "null"}]}
        tool["properties"]["result_ref"] = {"$ref": "#/$defs/NullableId"}
        remove_optional(tool, {"invocation": {"type": "string", "maxLength": 100}})
        remove_optional(defs["PackageMountView"], {"name": {"type": "string", "minLength": 1, "maxLength": 160}})
        remove_optional(defs["WorkflowStepView"], frozen["workflow_output_artifacts"])
        remove_optional(defs["WorkflowStepView"], frozen["workflow_retry_observation"])
        assert defs.pop("PublicModelDisplayEvent") == frozen["public_model_display_event"]
        assert defs.pop("ReadView") == read_view
        remove_optional(defs["Result_background_agents_list"], roster_view)
        remove_optional(defs["Result_background_agents_get"], roster_view)
    for index, row in enumerate(api["actions"]):
        action = row["action"]
        if action == "spaces.create":
            space_result(row["result_schema"])
            assert row["result_fields"][-3:] == ["controller_ref", "controller_state", "allowed_actions"]
            del row["result_fields"][-3:]
        elif action == "messages.list":
            for params in (row["params_schema"], row["plugin_payload_schema"],
                           schemas["request_schema"]["oneOf"][index]["properties"]["params"]):
                remove_optional(params, {"include_display": {"type": "boolean", "default": False}})
            remove_optional(row["result_schema"], {"display_events": display})
            assert row["result_fields"].pop() == "display_events"
        elif action == "executions.get":
            remove_optional(row["result_schema"], {"lifecycle": frozen["execution_lifecycle"]})
            assert row["result_fields"].pop() == "lifecycle"
        elif action == "tool_calls.get":
            assert row["result_schema"]["properties"]["result_ref"] == result_ref
            row["result_schema"]["properties"]["result_ref"] = {"$ref": "#/$defs/Id"}
        elif action in {"background_agents.list", "background_agents.get"}:
            remove_optional(row["result_schema"], roster_view)
        elif action == "assets.versions.accept":
            # 只还原旧目录展示：真实enforcement仍须显式内容授权，另由撤权行为测试证明。
            assert row.pop("content_authorization_required") is True


def test_frozen_full_catalog_and_schema_bundle_hashes():
    module = catalog()
    api = module.business_api()
    schemas = module.business_schema_bundle()
    normalized_api = deepcopy(api)
    normalized_schemas = deepcopy(schemas)
    normalized_defs = deepcopy(module.business_defs())
    tasks_get = next(row for row in normalized_api["actions"] if row["action"] == "tasks.get")
    # 已批准的合同变化：普通任务可没有工作流；其它字段仍受原四个摘要约束。
    for result in (normalized_api["$defs"]["Result_tasks_get"],
                   normalized_schemas["$defs"]["Result_tasks_get"],
                   normalized_defs["Result_tasks_get"], tasks_get["result_schema"]):
        assert "workflow_ref" in result["required"]
        assert result["properties"]["workflow_ref"] == {
            "anyOf": [{"$ref": "#/$defs/Id"}, {"type": "null"}]}
        result["properties"]["workflow_ref"] = {"$ref": "#/$defs/Id"}
    # ROUTE-02 只可选追加后台调度投影：锁住新定义与两处可选引用，再规范化比较原冻结目录。
    scheduling_schema = {"type": "object", "properties": {
        "state": {"type": "string", "enum": ["no_work", "queued", "running", "paused", "retiring", "retired",
                                             "model_unavailable", "wake_backoff", "stalled", "terminal", "unknown", "waiting_child"]},
        "reason_code": {"type": "string", "minLength": 0, "maxLength": 128},
        "pending_task_count": {"type": ["integer", "null"], "minimum": 0},
        "wake_signal_ids": {"type": "array", "items": {"$ref": "#/$defs/Id"}, "maxItems": 20},
        "failure_count": {"type": "integer", "minimum": 0}, "uncounted_count": {"type": "integer", "minimum": 0},
        "last_failure_at": {"$ref": "#/$defs/Timestamp"}, "next_attempt_at": {"$ref": "#/$defs/Timestamp"},
        "model_ready": {"type": ["boolean", "null"]}, "coverage": {"$ref": "#/$defs/Coverage"}},
        "required": ["state", "reason_code", "pending_task_count", "wake_signal_ids", "failure_count",
                     "uncounted_count", "last_failure_at", "next_attempt_at", "model_ready", "coverage"],
        "additionalProperties": False}
    scheduling_results = [definitions[name] for definitions in (normalized_api["$defs"], normalized_schemas["$defs"],
                                                                normalized_defs)
                          for name in ("Result_background_agents_get", "Result_tasks_get")]
    scheduling_results += [row["result_schema"] for row in normalized_api["actions"]
                           if row["action"] in {"background_agents.get", "tasks.get"}]
    assert len(scheduling_results) == 8
    for result in scheduling_results:
        assert "scheduling" not in result["required"]
        assert result["properties"].pop("scheduling") == {"$ref": "#/$defs/BackgroundSchedulingView"}
    for definitions in (normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs):
        assert definitions.pop("BackgroundSchedulingView") == scheduling_schema
    # ROUTE-05/G1 只可选追加已结束任务的结果视图：锁住新定义与 tasks.get 的可选引用。
    task_result_schema = {"type": "object", "properties": {
        "summary": {"type": "string", "minLength": 0, "maxLength": 4000},
        "summary_truncated": {"type": "boolean"},
        "report": {"type": "object", "properties": {
            "guidance": {"type": "string", "enum": [
                "not_applicable", "absent", "pending", "reserved", "submitted", "consumed", "rejected", "unknown"]},
            "wake": {"type": "string", "enum": ["not_applicable", "absent", "pending", "handled", "unknown"]}},
            "required": ["guidance", "wake"], "additionalProperties": False}},
        "required": ["summary", "summary_truncated", "report"], "additionalProperties": False}
    task_results = [definitions["Result_tasks_get"] for definitions in (
        normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs)]
    task_results += [row["result_schema"] for row in normalized_api["actions"] if row["action"] == "tasks.get"]
    assert len(task_results) == 4
    for result in task_results:
        assert "result" not in result["required"]
        assert result["properties"].pop("result") == {"$ref": "#/$defs/TaskResultView"}
    for definitions in (normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs):
        assert definitions.pop("TaskResultView") == task_result_schema
    # G7 只可选追加结果引用覆盖说明：锁住新定义与 TaskView/tasks.get 的可选引用；result_refs 形状不变。
    #   FLAG-7 B（MSG-029）：公开ID仍最多100个，另加必填omitted_count；两个计数都不设人为上限100。
    coverage_schema = {"type": "object", "properties": {
        "state": {"type": "string", "enum": ["complete", "partial", "legacy_unresolved", "unreadable"]},
        "unresolved_count": {"type": "integer", "minimum": 0},
        "omitted_count": {"type": "integer", "minimum": 0}},
        "required": ["state", "unresolved_count", "omitted_count"], "additionalProperties": False}
    coverage_schema["properties"]["diagnostics"] = json.loads((Path(__file__).parent / "fixtures"
        / "business_schema_compatible_extensions.json").read_text())["result_ref_coverage_diagnostics"]
    for definitions in (normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs):
        assert "result_ref_coverage" not in definitions["TaskView"]["required"]
        assert definitions["TaskView"]["properties"].pop("result_ref_coverage") == {"$ref": "#/$defs/ResultRefCoverage"}
        assert definitions.pop("ResultRefCoverage") == coverage_schema
    for result in task_results:
        assert "result_ref_coverage" not in result["required"]
        assert result["properties"].pop("result_ref_coverage") == {"$ref": "#/$defs/ResultRefCoverage"}
    # V07-03 只可选追加对象详情：锁住两个新定义与 workflows.get 的可选引用。
    step_summary_schema = {"type": "object", "properties": {
        "step_id": {"$ref": "#/$defs/Id"}, "name": {"type": "string", "minLength": 0, "maxLength": 256},
        "mode": {"type": "string", "minLength": 1, "maxLength": 64},
        "depends_on": {"type": "array", "items": {"$ref": "#/$defs/Id"}, "maxItems": 100},
        "conditional": {"type": "boolean"}, "foreach": {"type": "boolean"},
        "on_error": {"type": "string", "minLength": 0, "maxLength": 64}},
        "required": ["step_id", "name", "mode", "depends_on", "conditional", "foreach", "on_error"],
        "additionalProperties": False}
    detail_schema = {"type": "object", "properties": {
        "summary": {"type": "string", "minLength": 0, "maxLength": 4096},
        "io_contract": {"anyOf": [{"$ref": "#/$defs/IOContract"}, {"type": "null"}]},
        "steps": {"type": "array", "items": {"$ref": "#/$defs/WorkflowStepSummaryView"}, "maxItems": 100},
        "step_count": {"type": "integer", "minimum": 0}, "coverage": {"$ref": "#/$defs/Coverage"}},
        "required": ["summary", "io_contract", "steps", "step_count", "coverage"], "additionalProperties": False}
    detail_results = [definitions["Result_workflows_get"] for definitions in (
        normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs)]
    detail_results += [row["result_schema"] for row in normalized_api["actions"] if row["action"] == "workflows.get"]
    assert len(detail_results) == 4
    for result in detail_results:
        assert "detail" not in result["required"]
        assert result["properties"].pop("detail") == {"$ref": "#/$defs/WorkflowDetailView"}
    for definitions in (normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs):
        assert definitions.pop("WorkflowStepSummaryView") == step_summary_schema
        assert definitions.pop("WorkflowDetailView") == detail_schema
    # WF-07 只可选公开已有 foreach 配置：锁住准确 schema，再规范化比较原冻结目录。
    foreach_schema = {"type": "object", "properties": {
        "from": {"type": "string", "minLength": 3, "maxLength": 512},
        "batch_size": {"type": "integer", "minimum": 1, "maximum": 500},
        "max_parallel": {"type": "integer", "minimum": 1},
        "concurrency": {"type": "integer", "minimum": 1},
        "as": {"type": "string", "minLength": 1, "maxLength": 64},
        "max_batch_tokens": {"type": ["integer", "null"], "minimum": 1},
        "on_batch_error": {"type": "string", "enum": ["fail_fast", "continue"]},
        "mode": {"type": "string", "enum": ["map", "aggregate"]}},
        "required": ["from"], "additionalProperties": False}
    for definitions in (normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs):
        step = definitions["WorkflowStepDefinition"]
        assert "foreach" not in step["required"]
        assert step["properties"].pop("foreach") == foreach_schema
    # #49-1仅可选追加画布拓扑字段；先证明不进入required，再规范化比较原冻结目录。
    canvas = {"WorkflowDefinition": ("datasource_ids", "edges", "schedule_ids"),
              "WorkflowStepDefinition": ("description", "next_step_ids", "ui_position",
                                         "retry_policy", "depends_on", "tool_spec", "subworkflow_ref", "notification_spec", "profile")}
    for definitions in (normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs):
        for name, added in canvas.items():
            assert set(added) <= set(definitions[name]["properties"])
            assert not set(added) & set(definitions[name].get("required", []))
            for key in added:
                del definitions[name]["properties"][key]
    # W11 允许无归属后台 Agent，并追加只读工作状态与配额；先锁住新合同，再比较旧摘要。
    quota_fields = ("limit", "used", "available", "available_agents", "unassigned")
    quota_schema = {
        "type": "object",
        "properties": {**{key: {"type": ["integer", "null"], "minimum": 0} for key in quota_fields},
                       "over_limit": {"type": ["boolean", "null"]},
                       "unlimited": {"type": ["boolean", "null"]}, "coverage": {"$ref": "#/$defs/Coverage"}},
        "required": [*quota_fields, "over_limit", "unlimited", "coverage"], "additionalProperties": False,
    }
    for definitions in (normalized_api["$defs"], normalized_schemas["$defs"], normalized_defs):
        agent_view = definitions["AgentView"]
        assert agent_view["properties"]["space_id"] == {"$ref": "#/$defs/NullableId"}
        agent_view["properties"]["space_id"] = {"$ref": "#/$defs/Id"}
        assert "work_state" not in agent_view["required"]
        assert agent_view["properties"].pop("work_state") == {
            "type": "string", "enum": ["idle", "running", "waiting", "failed", "unknown"]}
        assert definitions.pop("BackgroundAgentQuotaView") == quota_schema
        result = definitions["Result_background_agents_list"]
        assert "quota" not in result["required"]
        assert result["properties"].pop("quota") == {"$ref": "#/$defs/BackgroundAgentQuotaView"}
    nullable_space_actions = {"background_agents.create", "background_agents.list", "tasks.assign", "tasks.submit", "agent_tree.get"}
    for index, row in enumerate(normalized_api["actions"]):
        if row["action"] in nullable_space_actions:
            request_params = normalized_schemas["request_schema"]["oneOf"][index]["properties"]["params"]
            for params in (row["params_schema"], row["plugin_payload_schema"], request_params):
                assert params["properties"]["space_id"] == {"$ref": "#/$defs/NullableId"}
                params["properties"]["space_id"] = deepcopy(normalized_defs["Id"])
        if row["action"] == "background_agents.list":
            result = row["result_schema"]
            assert "quota" not in result["required"]
            assert result["properties"].pop("quota") == {"$ref": "#/$defs/BackgroundAgentQuotaView"}
    _normalize_compatible_schema_additions(normalized_api, normalized_schemas, normalized_defs)
    _normalize_observability_extensions(normalized_api, normalized_schemas, normalized_defs)
    assert digest(normalized_api) == "d7f7859fded58ec5ab3e82a5dc8b1d363c7b45bb9a772deea17dcf54113df737"
    assert digest(normalized_schemas) == "d7883032c859fa4d2c7d6365d50e77b2d3f2cb6fa77904f355925bbf3dca2d4b"
    assert digest(normalized_defs) == "c2441120aa06032bd0aba9a5b83075f72d60d34f7cc69cd376b80779a5b9554a"
    assert digest(normalized_api["actions"]) == "2650124904f6384a5ccfc348bae539b8ed71b39cd6084e94f45b2405886ba021"
    assert module.BUSINESS_LIST_DEFAULT_ROWS == 50
    assert module.BUSINESS_LIST_MAX_ROWS == 100
    assert api["$defs"] == schemas["$defs"] == module.business_defs()
    api["$defs"]["Id"]["x-max-bytes"] = 999
    schemas["$defs"].clear()
    assert module.business_defs()["Id"]["x-max-bytes"] == 128


def test_task_workflow_ref_is_required_nullable_and_still_validates_ids():
    spec = catalog().business_action_spec('tasks.get')
    schema = spec.result_schema
    assert 'workflow_ref' in schema['required']
    assert schema['properties']['workflow_ref'] == {
        'anyOf': [{'$ref': '#/$defs/Id'}, {'type': 'null'}]}
    sample = schema_example(schema, schema)
    for value in (None, 'real-workflow-id'):
        assert spec.validate_result({**sample, 'workflow_ref': value})['workflow_ref'] == value
    for value in ('', False, 1, [], {}, '中' * 43):
        with pytest.raises(HostAPIError):
            spec.validate_result({**sample, 'workflow_ref': value})
    with pytest.raises(HostAPIError):
        spec.validate_result({key: value for key, value in sample.items() if key != 'workflow_ref'})


def test_legacy_143_actions_remain_byte_equivalent():
    specs = action_specs()
    # GAP158-W7 新增三个工作区写动作；它们不属于原 143 项冻结合同。
    added_actions = {"workspace.files.mkdir", "workspace.files.write", "workspace.files.delete"}
    # 资产图 Wave 2 新增九个 assets.* 动作（action_specs_asset_graph），同样不属于原 143 项。
    from agent_py_agent.agent.plugin_host.action_specs_asset_graph import ASSET_GRAPH_ACTIONS

    added_actions |= ASSET_GRAPH_ACTIONS
    assert added_actions <= specs.keys()
    old = {name: {"name": spec.name, "mode": spec.mode, "capabilities": sorted(spec.capabilities),
                  "schema": spec.payload_schema, "scope_requirements": list(spec.scope_requirements),
                  "any_capabilities": sorted(spec.any_capabilities)}
           for name, spec in specs.items() if not name.startswith("business.") and name not in added_actions}
    assert len(old) == 143
    # 飞书账号名是原合同唯一批准的变化，先核对完整新 schema，再以原 schema 校验冻结摘要。
    password = {"password": text(4096, 1)}
    user_id = {"user_id": text(256, 1)}
    username = {"login_username": {**text(256, 1),
                                    "description": "飞书登录账号名，不区分大小写；与 user_id 二选一。"}}
    login_options = {
        "tenant_or_app_key": {**text(256), "default": ""},
        "ttl_seconds": {**integer(604800, 1), "default": 86400},
        "totp_code": text(64, 1),
    }
    account_source = {"account_source": {"enum": ["local", "feishu"], "default": "local"}}
    frozen_login = closed({**user_id, **password}, {**account_source, **login_options})
    expected_login = closed(password, {**login_options, **account_source, **user_id, **username})
    expected_login["oneOf"] = [
        closed({**password, **user_id}, {**login_options, **account_source}),
        closed({**password, **username, "account_source": {"const": "feishu"}}, login_options),
    ]
    assert canonical_json(old["users.auth.login"]["schema"]) == canonical_json(expected_login)
    old["users.auth.login"]["schema"] = frozen_login
    assert digest(old) == "d3160bf300b61ec2142131bd4bf7822934e44feda0f43217119865249bdab924"
    assert action_spec("tasks.list").validate_payload({"thread_id": "thread-one"}) == {
        "thread_id": "thread-one", "limit": 50}
    assert action_spec("tasks.cancel").mode == "async"


def schema_nodes(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from schema_nodes(item)
    elif isinstance(value, list):
        for item in value:
            yield from schema_nodes(item)


def assert_local_closure(schema):
    for node in schema_nodes(schema):
        if "$ref" not in node:
            continue
        ref = node["$ref"]
        assert ref.startswith("#/")
        target = schema
        for part in ref[2:].split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
        assert isinstance(target, dict)


def test_all_102_native_plugin_bijections_modes_and_schema_closures():
    module = catalog()
    native = module.business_action_specs()
    rows = module.business_api()["actions"]
    assert len(native) == len(rows) == 102
    assert Counter(spec.host_mode for spec in native.values()) == {"read": 51, "write": 38, "async": 13}
    assert len({row["plugin_action"] for row in rows}) == 102
    assert set(action_specs()) == {n for n in action_specs() if not n.startswith("business.")} | {
        row["plugin_action"] for row in rows} | {"business.events.stream"}
    for row in rows:
        spec = native[row["action"]]
        assert module.business_action_spec(row["action"]) is spec
        assert module.business_action_spec(row["action"]).plugin_action == row["plugin_action"]
        assert module.business_native_action(row["plugin_action"]) == row["action"]
        assert spec.metadata == row
        host = action_spec(row["plugin_action"])
        assert host.mode == row["host_mode"] == spec.host_mode
        assert host.requires_idempotency == row["idempotency_required"] == spec.requires_idempotency
        assert host.capabilities == frozenset(row["capabilities"]) == spec.capabilities
        assert host.scope_requirements == tuple(row["scope_requirements"])
        assert not host.any_capabilities
        for field in ("params_schema", "plugin_payload_schema", "result_schema", "accepted_result_schema"):
            actual = getattr(spec, field)
            if field not in row:
                assert actual is None
                continue
            assert {key: item for key, item in actual.items() if key != "$defs"} == row[field]
            assert actual.get("additionalProperties") is False
            assert_local_closure(actual)
        assert host.payload_schema == spec.plugin_payload_schema
        for key, definition in host.payload_schema.get("$defs", {}).items():
            assert definition == module.business_defs()[key]
        assert_local_closure(spec.native_request_schema)
    with pytest.raises(TypeError):
        native["fake"] = next(iter(native.values()))
    for invalid in ("business.tasks.list", "TASKS.LIST", " tasks.list", "events.stream"):
        with pytest.raises(HostAPIError):
            module.business_action_spec(invalid)
    for invalid in ("tasks.list", "business.business.tasks.list", "business.events.stream"):
        with pytest.raises(HostAPIError):
            module.business_native_action(invalid)


def test_execution_and_human_ticket_capabilities_are_not_replaced():
    for action in ("background_agents.messages.send", "tasks.submit", "tasks.assign", "tasks.follow_up",
                   "subagents.messages.send", "workflows.run", "workflow_runs.resume"):
        assert {"business.execute", "execute"} <= required_capabilities("business." + action, {})
    assert {"business.control", "business.execute", "execute"} <= required_capabilities(
        "business.workflow_runs.resume", {})
    approve = action_spec("business.approvals.decide")
    assert approve.capabilities == {"business.approve", "interactions.respond"}
    assert "human_ticket" in approve.scope_requirements
    assert "response_ticket" in approve.payload_schema["required"]
    assert "decision" in approve.payload_schema["required"]
    assert action_spec("business.background_agents.retire").mode == "async"
    assert action_spec("business.subagents.messages.send").mode == "async"


def test_transport_only_stream_is_not_a_domain_action():
    module = catalog()
    stream = action_spec("business.events.stream")
    assert stream.mode == "stream" and not stream.requires_idempotency
    assert stream.capabilities == {"business.observe"}
    row = module.business_api()["transport_only_action_specs"][0]
    assert stream.scope_requirements == tuple(row["scope_requirements"])
    assert "business.events.stream" not in module.business_action_specs()
    assert_local_closure(stream.payload_schema)
    raw = wire("business.events.stream", {"filter": {"space_id": "space"}, "request_id": "request"})
    assert decode_call(raw).action == "business.events.stream"
    with pytest.raises(HostAPIError):
        decode_call(wire("business.events.stream", {"filter": {}, "request_id": "request"},
                         key="operation_key_0001"))


@pytest.mark.parametrize("action,payload,mode", [
    ("system.capabilities", {}, "read"),
    ("spaces.list", {}, "read"),
    ("tasks.list", {"filter": {"space_id": "space"}}, "read"),
    ("spaces.create", {"name": "中文空间", "mounts": [{"package_ref": "pack"}]}, "write"),
    ("spaces.update", {"space_id": "space", "name": "新名称", "expected_revision": 0}, "write"),
    ("interfaces.bind", {"surface_ref": "surface", "name": "入口", "space_ids": ["space"],
                         "default_space_id": "space", "controller": {"mode": "agent", "agent_id": "agent"}}, "write"),
    ("tasks.cancel", {"task_id": "task", "include_descendants": False, "expected_revision": 1}, "async"),
    ("tasks.submit", {"space_id": "space", "instruction": "检查"}, "async"),
    ("subagents.messages.send", {"run_id": "run", "text": "指导"}, "async"),
    ("workflow_runs.resume", {"workflow_run_id": "wrun", "expected_revision": 4}, "async"),
    ("approvals.decide", {"approval_id": "approval", "decision": "denied", "response_ticket": "opaque-ticket",
                          "expected_revision": 1}, "write"),
])
def test_real_decode_entrypoint_closed_payload_and_idempotency(action, payload, mode):
    key = "operation_key_0001" if mode in {"write", "async"} else None
    name = "business." + action
    call = decode_call(wire(name, payload, key=key))
    assert call.action == name
    assert action_spec(name).mode == mode
    with pytest.raises(HostAPIError):
        decode_call(wire(name, {**payload, "extra": 1}, key=key))
    with pytest.raises(HostAPIError):
        decode_call(wire(name, payload, key=None if key else "operation_key_0001"))


@pytest.mark.parametrize("path", ["direct", "ref", "nullable", "oneOf", "array", "additional", "pointer"])
def test_units_follow_local_references_and_only_matching_branches(path):
    identifier = {"type": "string", "minLength": 1, "maxLength": 128, "x-max-bytes": 128}
    ref = {"$ref": "#/$defs/Id"}
    field = {"direct": identifier, "ref": ref, "nullable": {"anyOf": [ref, {"type": "null"}]},
             "oneOf": {"oneOf": [ref, {"type": "integer"}]},
             "array": {"type": "array", "items": ref},
             "additional": {"type": "object", "additionalProperties": ref},
             "pointer": {"$ref": "#/$defs/escaped~1Id"}}[path]
    schema = {**closed({"value": field}), "$defs": {"Id": identifier, "escaped/Id": identifier}}
    def wrap(text):
        return [text] if path == "array" else ({"name": text} if path == "additional" else text)
    assert validate_object({"value": wrap("中" * 42 + "aa")}, schema)
    with pytest.raises(HostAPIError):
        validate_object({"value": wrap("中" * 43)}, schema)
    if path == "nullable":
        assert validate_object({"value": None}, schema) == {"value": None}
    if path == "oneOf":
        assert validate_object({"value": 7}, schema) == {"value": 7}


def test_anyof_uses_a_successful_units_branch_not_all_shape_matches():
    schema = closed({"value": {"anyOf": [{"type": "string", "x-max-bytes": 1},
                                        {"type": "string", "x-max-bytes": 128}]}})
    assert validate_object({"value": "中文"}, schema) == {"value": "中文"}
    with pytest.raises(HostAPIError):
        validate_object({"value": "中" * 43}, schema)


def test_ref_units_preserve_sibling_constraints_and_unique_arrays():
    schema = {**closed({"ids": {"$ref": "#/$defs/Ids"}}), "$defs": {
        "Ids": {"type": "array", "items": {"type": "string"}, "uniqueItems": True}}}
    with pytest.raises(HostAPIError):
        validate_object({"ids": ["same", "same"]}, schema)
    schema = {**closed({"id": {"$ref": "#/$defs/Id", "x-max-bytes": 4}}), "$defs": {
        "Id": {"type": "string", "x-max-bytes": 128}}}
    with pytest.raises(HostAPIError):
        validate_object({"id": "中文"}, schema)


@pytest.mark.parametrize("ref,defs", [
    ("https://example.invalid/schema", {}), ("file:///tmp/id.json", {}),
    ("#/$defs/missing", {}), ("#/$defs/A", {"A": {"$ref": "#/$defs/A"}}),
    ("#/$defs/A", {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}}),
])
def test_external_missing_and_alias_cycles_fail_closed(ref, defs):
    with pytest.raises(HostAPIError):
        validate_object({"id": "abc"}, {**closed({"id": {"$ref": ref}}), "$defs": defs})


def test_recursive_json_union_allows_scalars_but_stays_bounded():
    module = catalog()
    schema = module.standalone_schema({"type": "object", "additionalProperties": {"$ref": "#/$defs/JsonValue"}})
    value = {"text": "中文", "int": 1, "bool": True, "null": None, "array": [{"value": 0.2}]}
    assert validate_object(value, schema) == value
    deep = {}
    for _ in range(40):
        deep = {"nested": deep}
    with pytest.raises(HostAPIError):
        validate_object(deep, schema)


def workflow_payload():
    return {"definition": {"descriptor": {"id": "workflow", "kind": "workflow", "name": "流程",
        "access_targets": [], "data_sources": [], "credential_refs": [{"credential_ref": "opaque-ref"}],
        "io_contract": {}}, "steps": [{"step_id": "step", "name": "检查", "mode": "tool_call",
                                      "config": {"tool_name": "read_file"}}]}}


@pytest.mark.parametrize("action", ["business.workflows.create", "business.workflows.update"])
def test_only_exact_workflow_descriptor_credential_reference_is_allowed(action):
    payload = workflow_payload()
    if action.endswith("update"):
        payload.update(workflow_ref="workflow", expected_revision=0)
    assert decode_call(wire(action, payload, key="operation_key_0001")).action == action
    mutations = [lambda p: p.update(owner_id="injected"),
                 lambda p: p["definition"]["descriptor"].update(owner_id="injected"),
                 lambda p: p["definition"]["descriptor"]["credential_refs"][0].update(credential_ref="中" * 43),
                 lambda p: p["definition"]["descriptor"]["credential_refs"][0].update(credential_ref={"owner_id": "bad"}),
                 lambda p: p["definition"]["descriptor"].update(metadata={"credential_ref": "bad"}),
                 lambda p: p["definition"]["steps"][0]["config"].update(credential_ref="bad"),
                 lambda p: p["definition"]["steps"][0]["config"].update(__trusted=True)]
    for mutate in mutations:
        changed = deepcopy(payload)
        mutate(changed)
        with pytest.raises(HostAPIError):
            decode_call(wire(action, changed, key="operation_key_0001"))
    with pytest.raises(HostAPIError):
        decode_call(wire("execute.tool", {"thread_id": "thread", "tool_name": "x", "arguments": {
            "definition": {"descriptor": {"credential_refs": [{"credential_ref": "bad"}]}}}},
            key="operation_key_0001"))


def test_result_validators_close_data_and_distinguish_accepted_from_completed():
    module = catalog()
    spec = module.business_action_spec("tasks.submit")
    accepted = {"task_id": "task", "request_id": "request", "operation_id": "op", "state": "accepted"}
    assert spec.validate_result(accepted, accepted=True) == accepted
    with pytest.raises(HostAPIError):
        spec.validate_result({**accepted, "extra": True}, accepted=True)
    assert spec.validate_result({**accepted, "operation_id": None})["operation_id"] is None
    with pytest.raises(HostAPIError):
        spec.validate_result({**accepted, "operation_id": None}, accepted=True)
    with pytest.raises(HostAPIError):
        module.business_action_spec("spaces.list").validate_result({}, accepted=True)
    scope = module.business_action_spec("workflows.scope.get")
    data = {"scope": {"scope_mode": "spaces", "space_ids": ["中" * 43]}, "scope_revision": 1,
            "origin": {"kind": "host", "source_ref": None, "revision": 1}}
    with pytest.raises(HostAPIError):
        scope.validate_result(data)


def test_new_business_port_is_optional_and_does_not_claim_handler_wiring():
    from agent_py_agent.agent.plugin_host.composition import domain_ready
    original = HostDomainPorts("conversation", "users", "execution", "observations")
    assert original.business is None
    marker = object()
    assert replace(original, business=marker).business is marker
    assert not domain_ready("business.tasks.list", HostDomainPorts())
    assert not domain_ready("business.events.stream", HostDomainPorts())


def schema_example(schema, root):
    """只生成合同形状样本；完整冻结摘要另验，不用这些样本宣称领域执行成功。"""
    if "$ref" in schema:
        target = root
        for token in schema["$ref"][2:].split("/"):
            target = target[token.replace("~1", "/").replace("~0", "~")]
        schema = {**target, **{key: value for key, value in schema.items() if key != "$ref"}}
    if "const" in schema:
        return deepcopy(schema["const"])
    if "enum" in schema:
        return deepcopy(schema["enum"][0])
    for keyword in ("oneOf", "anyOf"):
        if keyword in schema:
            return schema_example(schema[keyword][0], root)
    kind = schema.get("type", "object")
    if isinstance(kind, list):
        kind = kind[0]
    if kind == "object":
        return {name: schema_example(schema["properties"][name], root) for name in schema.get("required", [])}
    if kind == "array":
        return [schema_example(schema["items"], root) for _ in range(schema.get("minItems", 0))]
    if kind == "null":
        return None
    if kind == "boolean":
        return False
    if kind in {"integer", "number"}:
        return max(schema.get("minimum", 0), schema.get("exclusiveMinimum", -1) + 1)
    if schema.get("format") == "date-time":
        return "2026-11-01T00:00:00Z"
    if "pattern" in schema:
        return "a" * (64 if "64" in schema["pattern"] else max(schema.get("minLength", 1), 1))
    return "x" * max(schema.get("minLength", 1), 1)


def test_every_frozen_action_through_real_decode_native_and_result_validators():
    module = catalog()
    checked = []
    for action, spec in module.business_action_specs().items():
        payload_schema = spec.plugin_payload_schema
        payload = schema_example(payload_schema, payload_schema)
        key = "operation_key_0001" if spec.requires_idempotency else None
        call = decode_call(wire(spec.plugin_action, payload, key=key))
        assert call.action == spec.plugin_action
        with pytest.raises(HostAPIError):
            decode_call(wire(spec.plugin_action, {**payload, "unexpected": True}, key=key))
        for required in payload_schema["required"]:
            missing = {name: value for name, value in payload.items() if name != required}
            with pytest.raises(HostAPIError):
                decode_call(wire(spec.plugin_action, missing, key=key))
        native_schema = spec.native_request_schema
        native = schema_example(native_schema, native_schema)
        assert validate_object(native, native_schema) == native
        with pytest.raises(HostAPIError):
            validate_object({**native, "unexpected": True}, native_schema)
        result_schema = spec.result_schema
        result = schema_example(result_schema, result_schema)
        assert spec.validate_result(result) == result
        with pytest.raises(HostAPIError):
            spec.validate_result({**result, "unexpected": True})
        for required in result_schema["required"]:
            with pytest.raises(HostAPIError):
                spec.validate_result({name: value for name, value in result.items() if name != required})
        if spec.accepted_result_schema is not None:
            accepted_schema = spec.accepted_result_schema
            accepted = schema_example(accepted_schema, accepted_schema)
            assert spec.validate_result(accepted, accepted=True) == accepted
            with pytest.raises(HostAPIError):
                spec.validate_result({**accepted, "unexpected": True}, accepted=True)
        if "limit" in payload_schema.get("properties", {}):
            assert payload_schema["properties"]["limit"]["default"] == module.BUSINESS_LIST_DEFAULT_ROWS
            assert payload_schema["properties"]["limit"]["maximum"] == module.BUSINESS_LIST_MAX_ROWS
            assert call.payload["limit"] == module.BUSINESS_LIST_DEFAULT_ROWS
            with pytest.raises(HostAPIError):
                decode_call(wire(spec.plugin_action, {**payload, "limit": 101}, key=key))
        checked.append(action)
    assert len(checked) == 102


def test_local_root_pointer_and_matching_object_oneof_units():
    identifier = {"type": "string", "x-max-bytes": 4}
    schema = closed({"definition": identifier, "value": {"oneOf": [
        closed({"kind": {"const": "id"}, "id": {"$ref": "#/properties/definition"}}),
        closed({"kind": {"const": "count"}, "count": {"type": "integer"}})]}})
    assert validate_object({"definition": "x", "value": {"kind": "count", "count": 1}}, schema)
    with pytest.raises(HostAPIError):
        validate_object({"definition": "x", "value": {"kind": "id", "id": "中文"}}, schema)


def test_business_capability_uses_original_live_grant_issuer_and_revocation(tmp_path):
    from agent_py_agent.agent import plugin_host_api as api
    from agent_py_agent.agent.plugin_host.authorization import (
        IngressIssuer,
        authorize_call,
        revalidate_call,
    )
    from agent_py_agent.tests.test_plugin_host_v2_grants import active_grant

    # 原真实安装/激活/令牌链，不启动 HTTP 或插件进程，不构造替身 AuthorizedCall。
    api.set_host_api_base("http://127.0.0.1:8420")
    issuer = IngressIssuer()
    try:
        _, _, entry, ref = active_grant(tmp_path / "legacy", capabilities=["read"])
        token = api.issue_host_api_env(ref, entry.manifest.plugin_id)[api.HOST_API_TOKEN_ENV]
        call = decode_call(wire("business.system.capabilities", {}))
        with pytest.raises(HostAPIError) as denied:
            authorize_call(issuer.ingress(token), call)
        assert denied.value.code == "CAPABILITY_DENIED"
        _, _, entry, ref = active_grant(tmp_path / "business", capabilities=["business.read"])
        token = api.issue_host_api_env(ref, entry.manifest.plugin_id)[api.HOST_API_TOKEN_ENV]
        authorized = authorize_call(issuer.ingress(token), call)
        assert authorized.binding.capabilities == {"business.read"}
        revalidate_call(authorized)
        with pytest.raises(HostAPIError):
            revalidate_call(replace(authorized))
        issuer.close()
        with pytest.raises(HostAPIError):
            revalidate_call(authorized)
    finally:
        issuer.close()
        api.set_host_api_base(None)


def test_optional_display_extensions_accept_old_result_shapes_and_keep_closed_fields():
    module = catalog()
    for action, additions in (
        ('spaces.create', ('controller_ref', 'controller_state', 'allowed_actions')),
        ('messages.list', ('display_events',)), ('executions.get', ('lifecycle',)),
    ):
        spec = module.business_action_spec(action)
        old_result = schema_example(spec.result_schema, spec.result_schema)
        assert not set(additions) & set(old_result)
        assert spec.validate_result(old_result) == old_result
        with pytest.raises(HostAPIError):
            spec.validate_result({**old_result, 'untrusted_extension': True})
    spec = module.business_action_spec('messages.list')
    old_params = schema_example(spec.plugin_payload_schema, spec.plugin_payload_schema)
    assert 'include_display' not in old_params
    assert decode_call(wire(spec.plugin_action, old_params)).payload['include_display'] is False
    assert decode_call(wire(spec.plugin_action, {**old_params, 'include_display': True})).payload['include_display'] is True
    with pytest.raises(HostAPIError):
        decode_call(wire(spec.plugin_action, {**old_params, 'include_display': 'false'}))


def test_workflow_public_event_addition_preserves_old_assistant_and_requires_origin():
    module = catalog()
    defs = module.business_defs()
    schema = module.standalone_schema(defs['PublicModelDisplayEvent'])
    old = {'schema': 'conversation_history_display.v1', 'kind': 'assistant_completed',
           'phase': 'completed', 'request_id': 'request', 'block_id': 'block', 'payload': {'text': '完成'}}
    assert validate_object(old, schema) == old
    incomplete = {**old, 'kind': 'system_message'}
    with pytest.raises(HostAPIError):
        validate_object(incomplete, schema)
    step_schema = module.standalone_schema(defs['PublicWorkflowStep'])
    step = schema_example(step_schema, step_schema)
    current = {**incomplete, 'thread_id': 'thread', 'task_id': None,
               'payload': {'text': '步骤状态', 'workflow_step': step}}
    assert validate_object(current, schema) == current
    paused = {**current, 'payload': {'text': '等待恢复', 'workflow_step': {**step, 'status': 'paused_for_resume'}}}
    assert validate_object(paused, schema) == paused
    for changed in ({'status': 'done'}, {'seq': -1}, {'private_input': 'untrusted'}):
        invalid = {**current, 'payload': {'text': '步骤状态', 'workflow_step': {**step, **changed}}}
        with pytest.raises(HostAPIError):
            validate_object(invalid, schema)
    for missing in ('thread_id', 'task_id'):
        with pytest.raises(HostAPIError):
            validate_object({key: value for key, value in current.items() if key != missing}, schema)


def test_scope_command_expansion_never_makes_empty_spaces_a_persisted_scope():
    module = catalog()
    defs = module.business_defs()
    command = module.standalone_schema(defs['ScopeSetCommand'])
    persisted = module.standalone_schema(defs['Scope'])
    for value in ({'scope_mode': 'owner_global', 'space_ids': []},
                  {'scope_mode': 'spaces', 'space_ids': ['space']},
                  {'scope_mode': 'unassigned', 'space_ids': []}):
        assert validate_object(value, command) == validate_object(value, persisted) == value
    clearing = {'scope_mode': 'spaces', 'space_ids': []}
    assert validate_object(clearing, command) == clearing
    with pytest.raises(HostAPIError):
        validate_object(clearing, persisted)
    for schema in (command, persisted):
        with pytest.raises(HostAPIError):
            validate_object({'scope_mode': 'spaces', 'space_ids': ['space', 'space']}, schema)
        with pytest.raises(HostAPIError):
            validate_object({'scope_mode': 'spaces', 'space_ids': ['中' * 64]}, schema)


def test_optional_result_coverage_diagnostic_preserves_unknown_source_effect():
    module = catalog()
    schema = module.standalone_schema(module.business_defs()['ResultRefCoverage'])
    old = {'state': 'partial', 'unresolved_count': 1, 'omitted_count': 0}
    assert validate_object(old, schema) == old
    item = {'error_code': 'DELIVERY_OBSERVATION_BUDGET_EXCEEDED', 'coverage': 'partial',
            'stage': 'delivery_observation', 'effect_outcome': 'not_started',
            'source_effect_outcome': 'unknown', 'next_action': '读取原执行回执核对'}
    current = {**old, 'diagnostics': [item]}
    assert validate_object(current, schema) == current
    with_type = {**old, 'diagnostics': [{**item, 'exception_type': 'PermissionError'}]}
    assert validate_object(with_type, schema) == with_type
    for forged in ({'coverage': 'complete'}, {'source_effect_outcome': 'not_started'},
                   {'effect_outcome': 'committed'}, {'private_input': 'untrusted'}, {'exception_type': 1}):
        with pytest.raises(HostAPIError):
            validate_object({**old, 'diagnostics': [{**item, **forged}]}, schema)


def test_result_reference_expansion_accepts_old_ids_without_unbounded_strings():
    module = catalog()
    spec = module.business_action_spec('tool_calls.get')
    original = schema_example(spec.result_schema, spec.result_schema)
    full_ref = 'tool-operation://' + 'r' * 120 + '/' + 'o' * 120
    assert 128 < len(full_ref) <= 512
    for ref in ('old-operation-id', full_ref):
        value = {**original, 'result_ref': ref}
        assert spec.validate_result(value) == value
    for invalid in ('', 'x' * 513):
        with pytest.raises(HostAPIError):
            spec.validate_result({**original, 'result_ref': invalid})


def test_message_execution_association_is_optional_and_never_a_tool_ownership_claim():
    module = catalog()
    schema = module.standalone_schema(module.business_defs()['MessageView'])
    old = schema_example(schema, schema)
    assert not {'input_ref', 'execution_refs', 'association_coverage', 'association_reason'} & set(old)
    assert validate_object(old, schema) == old
    current = {**old, 'input_ref': None, 'execution_refs': [{'run_id': 'run', 'attempt_id': 'attempt'}],
               'association_coverage': 'partial',
               'association_reason': 'ATTEMPT_CONTEXT_NOT_EXCLUSIVE_TOOL_OWNERSHIP'}
    assert validate_object(current, schema) == current
    with pytest.raises(HostAPIError):
        validate_object({**current, 'execution_refs': [{'run_id': 'run'}]}, schema)
    with pytest.raises(HostAPIError):
        validate_object({**current, 'execution_refs': [{'run_id': 'run', 'attempt_id': 'attempt',
                                                       'exclusive_tool_owner': True}]}, schema)


def test_workflow_retry_observation_is_optional_bounded_and_keeps_old_step_dto():
    module = catalog()
    schema = module.standalone_schema(module.business_defs()['WorkflowStepView'])
    old = schema_example(schema, schema)
    assert 'retry_observation' not in old
    assert validate_object(old, schema) == old
    row = {'attempt': 1, 'attempt_id': 'attempt-one', 'error_code': 'PATH_NOT_FOUND',
           'next_delay_seconds': 3, 'occurred_at': '2026-11-13T00:00:00Z'}
    observation = {'attempt_count': 2, 'max_attempts': 2, 'current_attempt_id': 'attempt-two',
                   'history': [row], 'coverage': 'complete'}
    assert validate_object({**old, 'retry_observation': observation}, schema)
    for patch in ({'max_attempts': 0}, {'history': [row] * 21}, {'coverage': 'invented'},
                  {'current_attempt_id': 42}, {'private_input': 'synthetic'}):
        with pytest.raises(HostAPIError):
            validate_object({**old, 'retry_observation': {**observation, **patch}}, schema)
    with pytest.raises(HostAPIError):
        validate_object({**old, 'retry_observation': {**observation,
            'history': [{**row, 'error_message': 'synthetic private detail'}]}}, schema)


def test_domain_message_result_names_utf8_limit_without_returning_content():
    from agent_py_agent.agent.conversation.business_access import BusinessError, validate_result

    module = catalog()
    spec = module.business_action_spec('messages.list')
    result = schema_example(spec.result_schema, spec.result_schema)
    message_schema = module.standalone_schema(module.business_defs()['MessageView'])
    item = schema_example(message_schema, message_schema)
    # 字符合同仍合法，UTF8字节超原65536上界；不放宽任何原单位限制。
    value = '中' * 21846
    assert len(value) < message_schema['properties']['text']['maxLength']
    with pytest.raises(BusinessError) as failure:
        validate_result('messages.list', {**result, 'items': [{**item, 'text': value}]})
    error = failure.value
    assert error.code == 'DOMAIN_RESULT_INVALID'
    assert error.details['field_path'] == '$.items[0].text'
    assert error.details['constraint'] == 'x-max-bytes'
    assert error.details['expected'] == 65536 and error.details['actual_length'] == 65538
    assert error.details['length_unit'] == 'utf8_bytes'
    assert '不要重新发起写操作' in error.details['next_action']
    assert value not in json.dumps(error.details, ensure_ascii=False)
    valid = {**result, 'items': [{**item, 'text': '中' * 21845 + 'a'}]}
    assert validate_result('messages.list', valid) == valid


@pytest.mark.parametrize('text_value,field_schema,constraint,expected,length,unit', [
    ('合成', {'type': 'string', 'maxLength': 1}, 'maxLength', 1, 2, 'characters'),
    ('合成', {'type': 'string', 'x-max-bytes': 5}, 'x-max-bytes', 5, 6, 'utf8_bytes'),
    ('\ud800', {'type': 'string'}, 'utf8', 'valid UTF-8', None, None),
])
def test_schema_diagnostic_preserves_units_and_encoding_without_values(
        text_value, field_schema, constraint, expected, length, unit):
    with pytest.raises(HostAPIError) as failure:
        validate_object({'value': text_value}, closed({'value': field_schema}))
    details = failure.value.details
    assert details['field_path'] == '$.value'
    assert details['constraint'] == constraint and details['expected'] == expected
    if length is not None:
        assert details['actual_length'] == length and details['length_unit'] == unit
    assert text_value not in json.dumps(details, ensure_ascii=False)
