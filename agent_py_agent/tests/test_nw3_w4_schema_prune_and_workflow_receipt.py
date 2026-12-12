"""验证工具 Schema 裁剪不可达定义，保留环引用和无法安全裁剪的结构。"""
from __future__ import annotations

import copy

from agent_py_agent.agent.backends.tool_schema import (
    _prune_unreachable_defs,
    tool_model_spec_to_input_schema,
)
from agent_py_agent.agent.tooling.models import ToolModelSpec


def test_prune_unreachable_defs_handles_transitive_cycles_and_pops_empty_defs():
    cyclic_spec = ToolModelSpec(
        name="cyclic_probe",
        description="可达闭包测试",
        input_schema={
            "type": "object",
            "properties": {"root": {"$ref": "#/$defs/NodeA"}},
            "$defs": {
                "NodeA": {
                    "type": "object",
                    "properties": {"next": {"$ref": "#/$defs/NodeB"}},
                },
                "NodeB": {
                    "type": "object",
                    "properties": {
                        "leaf": {"$ref": "#/$defs/NodeC"},
                        "back": {"$ref": "#/$defs/NodeA"},
                    },
                },
                "NodeC": {"type": "string"},
                "DeadX": {"type": "object", "properties": {"y": {"$ref": "#/$defs/DeadY"}}},
                "DeadY": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    )
    pruned_cyclic = tool_model_spec_to_input_schema(cyclic_spec)
    assert list(pruned_cyclic["$defs"].keys()) == ["NodeA", "NodeB", "NodeC"]

    unused_only_spec = ToolModelSpec(
        name="unused_only",
        description="全不可达测试",
        input_schema={
            "type": "object",
            "properties": {"x": {"type": "string"}},
            "$defs": {"Unused": {"type": "string"}},
            "additionalProperties": False,
        },
    )
    pruned_unused = tool_model_spec_to_input_schema(unused_only_spec)
    assert "$defs" not in pruned_unused

    empty_defs_spec = ToolModelSpec(
        name="empty_defs",
        description="空defs移除测试",
        input_schema={
            "type": "object",
            "properties": {"x": {"type": "string"}},
            "$defs": {},
            "additionalProperties": False,
        },
    )
    pruned_empty = tool_model_spec_to_input_schema(empty_defs_spec)
    assert "$defs" not in pruned_empty


def test_prune_unreachable_defs_fails_safe_on_non_plain_or_missing_refs():
    direct_only_cases = [
        {
            "type": "object",
            "properties": {"x": {"$ref": "#"}},
            "$defs": {"Unused": {"type": "string"}},
        },
        {
            "type": "object",
            "properties": {"x": {"$ref": "#/$defs/MissingDef"}},
            "$defs": {"Unused": {"type": "string"}},
        },
        {
            "type": "object",
            "properties": {"x": {"$ref": 123}},
            "$defs": {"Unused": {"type": "string"}},
        },
    ]
    spec_cases = [
        {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"$ref": "#/properties/a"}},
            "$defs": {"Unused": {"type": "string"}},
        },
        {
            "type": "object",
            "properties": {"x": {"$ref": "#/$defs/Used/properties/inner"}},
            "$defs": {
                "Used": {"type": "object", "properties": {"inner": {"type": "string"}}},
                "Unused": {"type": "integer"},
            },
        },
        {
            "type": "object",
            "properties": {"x": {"type": "string"}},
            "$defs": {
                "UnusedWithNonPlain": {
                    "type": "object",
                    "properties": {"self_ref": {"$ref": "#/properties/x"}},
                },
                "OtherUnused": {"type": "string"},
            },
        },
    ]
    for raw in direct_only_cases:
        snapshot = copy.deepcopy(raw)
        assert _prune_unreachable_defs(raw) == snapshot
    for raw in spec_cases:
        snapshot = copy.deepcopy(raw)
        assert _prune_unreachable_defs(raw) == snapshot
        spec = ToolModelSpec(name="failsafe_probe", description="安全退回", input_schema=snapshot)
        rendered = tool_model_spec_to_input_schema(spec)
        assert rendered == snapshot
