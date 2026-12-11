"""工具参数被拒时的填写提示：只在 schema 真接受时才建议写 []/{}；放错层的字段只在封闭对象上提示。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.contracts.tool_input_schema import validate_tool_input


# 只有空数组/空对象本身合规时才提示"写 []/{}"；有下限、必填子字段或分支的字段不给会再次被拒的建议。
def test_empty_value_hint_only_when_the_schema_accepts_it(monkeypatch):
    schema = {"type": "object", "properties": {
        "free": {"type": "array"}, "some": {"type": "array", "minItems": 1},
        "loose": {"type": "object"}, "strict": {"type": "object", "required": ["a"]}}}
    issues = {issue.path: issue.details for issue in
              validate_tool_input({"free": "", "some": "", "loose": " ", "strict": ""}, schema).issues}
    assert issues["$.free"] == {"expected_type": "array", "empty_value": "[]", "actual_empty": "string"}
    assert issues["$.some"] == {"expected_type": "array", "actual_empty": "string"}
    assert issues["$.loose"] == {"expected_type": "object", "empty_value": "{}", "actual_empty": "string"}
    assert issues["$.strict"] == {"expected_type": "object", "required_fields": ["a"], "actual_empty": "string"}
    assert "actual_empty" not in validate_tool_input({"free": "x"}, schema).issues[0].details
    # 超过解析上限的字符串不解析，也不说它"解析不了"。
    from agent_py_agent.agent.contracts import tool_input_schema

    monkeypatch.setattr(tool_input_schema, "_MAX_CONTAINER_COERCION_CHARS", 8)
    long_text = validate_tool_input({"loose": '{"a": "long enough"}'}, schema).issues[0]
    assert long_text.details["actual_json_text"] == "unchecked"
    # 枚举不合法时列出可选值（schema 声明的常量），不再只回"enum 校验失败"。
    from agent_py_agent.agent.tooling.executor import _render_validation_issues

    enum_schema = {"type": "object", "properties": {"decision": {"type": "string", "enum": ["active", "ignored", "pending"]}}}
    rendered = _render_validation_issues([issue.to_dict() for issue in
                                          validate_tool_input({"decision": "accepted"}, enum_schema).issues])
    assert rendered == '$.decision: 只能是 "active"、"ignored"、"pending" 之一'


# 字段指路表只能挂在封闭对象上、只列未声明的字段名；校验器把指路文字带进结构化详情，渲染时接在允许字段后面。
def test_misplaced_field_hints_only_on_closed_objects_and_undeclared_names():
    from agent_py_agent.agent.contracts.tool_input_schema import MISPLACED_FIELD_HINTS_KEY
    from agent_py_agent.agent.tooling.executor import _render_validation_issues
    from agent_py_agent.agent.tooling.input_schema import canonicalize_tool_input_schema

    closed = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False}
    hinted = {**closed, MISPLACED_FIELD_HINTS_KEY: {"b": "写到 a"}}
    assert canonicalize_tool_input_schema(hinted)[MISPLACED_FIELD_HINTS_KEY] == {"b": "写到 a"}
    for bad in ({**closed, MISPLACED_FIELD_HINTS_KEY: {"a": "写到 a"}}, {**hinted, "additionalProperties": True},
                {**closed, MISPLACED_FIELD_HINTS_KEY: {"b": " "}}, {**closed, MISPLACED_FIELD_HINTS_KEY: {}}):
        with pytest.raises(ValueError, match=MISPLACED_FIELD_HINTS_KEY):
            canonicalize_tool_input_schema(bad)
    issue = validate_tool_input({"b": 1}, hinted).issues[0]
    assert issue.details == {"allowed_fields": ["a"], "moved_hint": "写到 a"}
    assert _render_validation_issues([issue.to_dict()]) == "$.b: 未声明字段(该工具不接受额外参数)；当前层允许字段: a；写到 a"
