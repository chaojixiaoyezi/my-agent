"""插件宿主授权词表、保留动作冻结目录与 schema 校验单元的纯合同回归；业务动作目录已随业务空间移除。"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest

from agent_py_agent.agent.plugin_host.action_specs import (
    action_spec,
    action_specs,
    required_capabilities,
)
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


def test_exact_vocabulary_and_no_grant_upgrade():
    business = {"business.read", "business.configure", "business.execute", "business.control",
                "business.observe", "business.govern", "business.approve"}
    old = {"read", "write", "chat.history", "chat", "threads.manage", "requests.cancel", "execute",
           "users.read", "users.manage", "act_as_user", "interactions.read", "interactions.respond",
           "tasks.read", "tasks.control", "goals.read", "goals.control", "memory.read", "artifacts.read",
           "assets.read", "assets.write", "recorder.control",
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
    """锁住合法新合同的完整形状后，单独校验展示事件与可选字段。"""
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


def test_retained_plugin_actions_match_frozen_catalog():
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
    # 从 0b16aca5c 的原 140 项冻结目录只扣除 db24cec43 移除的五项；
    # 保留项的名称、授权、作用域、模式和整个 schema 仍参与冻结摘要。
    retired = {"datasources.list", "datasources.save", "datasources.test",
               "datasources.schema.inspect", "datasources.migrate"}
    assert retired.isdisjoint(specs)
    assert len(old) == 135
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
    # 监控通知多出三个可选项（加急、失败也加急、另行通知）；必填项不变，去掉它们后仍是原 schema。
    delivery = deepcopy(old["monitors.delivery.update"]["schema"])
    policy = delivery["properties"]["delivery_policy"]
    assert not {"urgent", "urgent_on_failure", "notify"} & set(policy["required"])
    kinds = {"type": "array", "maxItems": 3, "items": {"type": "string", "enum": ["app", "sms", "phone"]}}
    urgent, on_failure, notify = (policy["properties"].pop(name) for name in ("urgent", "urgent_on_failure", "notify"))
    assert {key: urgent[key] for key in kinds} == {key: notify["properties"]["urgent"][key] for key in kinds} == kinds
    assert on_failure["type"] == "boolean" and notify["type"] == ["object", "null"]
    assert set(notify["properties"]) == {"people", "urgent"} and notify["additionalProperties"] is False
    old["monitors.delivery.update"]["schema"] = delivery
    assert digest(old) == "492b60a59062bc1d39b9523e64c44e02bb5b3f0305838d78472fb460f4488814"
    assert action_spec("tasks.list").validate_payload({"thread_id": "thread-one"}) == {
        "thread_id": "thread-one", "limit": 50}
    assert action_spec("tasks.cancel").mode == "async"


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


def test_local_root_pointer_and_matching_object_oneof_units():
    identifier = {"type": "string", "x-max-bytes": 4}
    schema = closed({"definition": identifier, "value": {"oneOf": [
        closed({"kind": {"const": "id"}, "id": {"$ref": "#/properties/definition"}}),
        closed({"kind": {"const": "count"}, "count": {"type": "integer"}})]}})
    assert validate_object({"definition": "x", "value": {"kind": "count", "count": 1}}, schema)
    with pytest.raises(HostAPIError):
        validate_object({"definition": "x", "value": {"kind": "id", "id": "中文"}}, schema)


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
