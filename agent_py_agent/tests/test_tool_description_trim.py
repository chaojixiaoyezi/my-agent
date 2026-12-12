from __future__ import annotations

"""工具说明精简合同单测，保持字段、类型、枚举和必填约束。

- create_subagents：7101c9fa2 起顶层只剩 items/batch_summary，派工字段只在 items[] 里出现并各带完整说明（不再写
  “同顶层 X。”）；保留本项的 goal/description，input_media_refs（第 14 条）只在开关打开时出现。
- remember：batch 单项外层 scope 只写“同顶层 scope。”，内部子字段说明与结构从顶层唯一来源同源继承。
- user_config：points.<点>.profile_id 只写“同 profile_id”，changes.profile_id 保留完整说明。
"""

import json
from copy import deepcopy

import pytest

from agent_py_agent.agent.agent_core.orchestration.tool_spec_data import (
    _CREATE_INPUT_MEDIA_DETAILS,
    _CREATE_PARAMETER_DETAILS,
)
from agent_py_agent.agent.agent_core.orchestration.tool_spec_schemas import create_parameter_schema
from agent_py_agent.agent.agent_core.orchestration.tool_specs import (
    _with_role_template_index,
    build_create_subagents_model_spec,
)
from agent_py_agent.agent.capability.memory_tool import build_remember_model_spec
from agent_py_agent.agent.tooling.user_config_tool import UserConfigTool


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_delegation_and_progress_fit_full_schema_with_scoped_detail(tmp_path, provider):
    from agent_py_agent.agent.backends.tool_schema import tool_model_spec_to_anthropic_tool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests._tool_runtime_harness import canonical_test_call
    from scripts.check_tool_schema_budget import MAX_TOOL_SCHEMA_TOKENS, measure_tool_spec

    owner = {} if provider == "local" else {
        "my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user", "my_agent_owner_id": "ou_schema",
    }
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                                    execution_mode="local_unmanaged", tool_catalog_mode="full", enable_plugins=False, **owner), tmp_path)
    snapshot = agent.tools.runtime_snapshot(run_id="schema")
    sizes = {}
    for name, field in (("create_subagents", "description"), ("task_progress", "correction")):
        spec = snapshot.runtime(name).model_spec
        public = tool_model_spec_to_anthropic_tool(spec)
        sizes[name] = measure_tool_spec(public)[0]
        request = {"name": name, "pointer": f"/properties/items/items/properties/{field}"}
        call = canonical_test_call(snapshot, "tool_search", {"schema_request": request}, call_id=name)
        result = agent.tools.execute_tool(call, runtime_snapshot=snapshot, write_boundary=None).result
        assert result.status == "succeeded", result.output
        page = json.loads(result.output)["tool_schema_detail"]
        assert not page["next_cursor"] and page["schema_hash"] == spec.schema_hash
        assert json.loads(page["fragment"]) == public["input_schema"]["properties"]["items"]["items"]["properties"][field]
    assert max(sizes.values()) <= MAX_TOOL_SCHEMA_TOKENS, sizes


# 函数用途: 去掉一棵 Schema 里所有 description，只比结构、类型与枚举。
def _without_descriptions(value):
    if isinstance(value, dict):
        return {key: _without_descriptions(item) for key, item in value.items() if key != "description"}
    if isinstance(value, list):
        return [_without_descriptions(item) for item in value]
    return value


# LLM: items-only 合同下没有顶层同名字段可指回；每个 item 字段自带完整说明，形状与规范参数 schema 一致。
# 函数用途: 锁定 create_subagents 模型 schema 的字段集合、说明来源与结构不变。
@pytest.mark.parametrize("input_media", [False, True])
def test_create_subagents_items_carry_full_descriptions_without_changing_shapes(input_media):
    spec = build_create_subagents_model_spec(input_media=input_media)
    schema = spec.input_schema
    top = schema["properties"]
    items = top["items"]["items"]["properties"]
    shapes = create_parameter_schema(input_media=input_media)["items"]["items"]["properties"]
    full = _with_role_template_index(
        {**_CREATE_PARAMETER_DETAILS, **(_CREATE_INPUT_MEDIA_DETAILS if input_media else {})}
    )
    assert set(top) == {"items", "batch_summary"} and schema["required"] == ["items"]
    assert ("input_media_refs" in json.dumps(schema, ensure_ascii=False)) is input_media, "开关关闭时说明里不出现 input_media_refs"
    assert set(items) == set(shapes)
    for name, shape in items.items():
        assert shape["description"] == full[name], name
        assert "同顶层" not in shape["description"], name
        assert _without_descriptions(shape) == _without_descriptions(shapes[name]), name
    assert items["covers"]["description"] == _CREATE_PARAMETER_DETAILS["covers"]
    assert top["items"]["items"]["required"] == ["goal"]


def test_remember_batch_scope_is_the_top_level_scope_without_repeated_text():
    schema = build_remember_model_spec().input_schema
    top_scope = schema["properties"]["scope"]
    batch_scope = schema["properties"]["operations"]["items"]["properties"]["scope"]
    assert batch_scope["description"] == "同顶层 scope。"
    assert batch_scope["properties"] == top_scope["properties"]
    assert all(bool(shape.get("description")) for shape in batch_scope["properties"].values())
    assert _without_descriptions(batch_scope) == _without_descriptions(top_scope)
    assert "personal/personal" in top_scope["description"]
    assert top_scope["properties"]["scope_key"]["description"]


def test_user_config_point_profile_ids_reference_the_shared_field():
    changes = deepcopy(UserConfigTool.model_spec.input_schema["properties"]["changes"]["properties"])
    point_ids = [path for path in changes if path.startswith("points.") and path.endswith(".profile_id")]
    assert point_ids
    for path in point_ids:
        assert changes[path] == {"type": "string", "description": "同 profile_id，只作用于本接入点。"}
    assert "Decision 编号" in changes["profile_id"]["description"]
