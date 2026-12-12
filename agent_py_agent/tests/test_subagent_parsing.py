"""子代理解析测试 - parsing.py JSON解析、字段提取、错误处理。"""
from __future__ import annotations

from agent_py_agent.agent.common.value_parsing import text_or_sequence_strings as _string_list
from agent_py_agent.agent.subagents.parsing import (
    _dict_list,
    _int_value,
    _normalize_runner_items,
    _split_allowed_items,
    _strip_json_fence,
    parse_parent_planner_output,
)


class TestParseParentPlannerOutput:
    """parse_parent_planner_output 函数测试。"""

    def test_parse_valid_planner_result(self):
        """解析有效的父代理规划器结果。"""
        text = '[PARENT_PLANNER_RESULT]\n{"decision": "DISPATCH", "summary": "规划摘要"}\n[/PARENT_PLANNER_RESULT]'
        result = parse_parent_planner_output(text)
        assert result.found is True
        assert result.ok is True
        assert result.decision == "DISPATCH"
        assert result.summary == "规划摘要"

    def test_parse_decision_from_should_dispatch(self):
        """没有 decision 字段时根据 should_dispatch 推断。"""
        text = '[PARENT_PLANNER_RESULT]\n{"should_dispatch": true}\n[/PARENT_PLANNER_RESULT]'
        result = parse_parent_planner_output(text)
        assert result.decision == "DISPATCH"

    def test_parse_suggested_max_runners(self):
        """验证 suggested_max_runners 字段。"""
        text = '[PARENT_PLANNER_RESULT]\n{"suggested_max_runners": 5}\n[/PARENT_PLANNER_RESULT]'
        result = parse_parent_planner_output(text)
        assert result.suggested_max_runners == 5

    def test_parse_complete_planner_json_without_end_marker(self):
        """父级规划器缺少结束标记但 JSON 完整时仍可恢复。"""
        text = '[PARENT_PLANNER_RESULT]\n{"decision": "HEARTBEAT_OK", "summary": "已观察"}\n'
        result = parse_parent_planner_output(text)
        assert result.found is True
        assert result.ok is True
        assert result.decision == "HEARTBEAT_OK"
        assert result.summary == "已观察"


class TestStripJsonFence:
    """_strip_json_fence 函数测试。"""

    def test_no_fence(self):
        """无代码块时直接返回。"""
        text = '{"key": "value"}'
        assert _strip_json_fence(text) == text

    def test_json_fence_removed(self):
        """移除 ```json 包裹。"""
        text = '```json\n{"key": "value"}\n```'
        assert _strip_json_fence(text) == '{"key": "value"}'

    def test_triple_backticks_removed(self):
        """移除不带语言的 ``` 包裹。"""
        text = '```\n{"key": "value"}\n```'
        assert _strip_json_fence(text) == '{"key": "value"}'

    def test_whitespace_stripped(self):
        """验证首尾空白被清理。"""
        text = '  \n{"key": "value"}\n  '
        assert _strip_json_fence(text) == '{"key": "value"}'


class TestHelpers:
    """辅助函数测试。"""

    def test_dict_list_from_list(self):
        """_dict_list 处理列表输入。"""
        result = _dict_list([{"a": 1}, {"b": 2}])
        assert len(result) == 2
        assert result[0] == {"a": 1}

    def test_dict_list_from_non_list(self):
        """_dict_list 非列表输入返回空列表。"""
        assert _dict_list("not a list") == []
        assert _dict_list(None) == []

    def test_string_list_from_list(self):
        """_string_list 处理列表输入。"""
        result = _string_list(["a", "b", "c"])
        assert result == ["a", "b", "c"]

    def test_string_list_from_string(self):
        """_string_list 处理字符串输入。"""
        result = _string_list("single")
        assert result == ["single"]

    def test_string_list_filters_empty(self):
        """_string_list 过滤空白字符串。"""
        result = _string_list(["a", "", "  ", "b"])
        assert result == ["a", "b"]

    def test_string_list_non_list_returns_empty(self):
        """_string_list 非列表非字符串返回空。"""
        assert _string_list(123) == []

    def test_int_value_from_int(self):
        """_int_value 处理整数。"""
        assert _int_value(42) == 42

    def test_int_value_from_float(self):
        """_int_value 处理浮点数。"""
        assert _int_value(3.14) == 3

    def test_int_value_from_string(self):
        """_int_value 处理数字字符串。"""
        assert _int_value("42") == 42
        assert _int_value("3.7") == 3

    def test_int_value_from_bool(self):
        """_int_value 处理布尔值。"""
        assert _int_value(True) == 1
        assert _int_value(False) == 0

    def test_int_value_invalid_returns_zero(self):
        """_int_value 无效输入返回0。"""
        assert _int_value("not a number") == 0
        assert _int_value(None) == 0

    def test_split_allowed_items(self):
        """_split_allowed_items 拆分授权项。"""
        items = ["a", "b", "c", "d"]
        allowed = {"a", "c"}
        accepted, ignored = _split_allowed_items(items, allowed)
        assert accepted == ["a", "c"]
        assert ignored == ["b", "d"]

    def test_normalize_runner_items(self):
        """_normalize_runner_items 规范化 runner 项。"""
        items = [
            {"name": "item1", "count": 5, "active": True},
            {"name": "item2", "tags": ["t1", "t2"]},
        ]
        result = _normalize_runner_items(items)
        assert result[0]["name"] == "item1"
        assert result[0]["count"] == 5
        assert result[1]["tags"] == ["t1", "t2"]
