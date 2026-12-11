# LLM: 同时验证 provider Schema 不可达 $defs 裁剪与 WorkflowsTool 失败步骤结构化回执；隔离临时目录运行，不触碰真实宿主状态。
# 模块用途: 锁定 NW3-W4（INIT-CTX Bucket A.1 + LIVE4V-P2-01）在工具裁剪、描述符引导保留与工作流失败诊断上的核心契约。
from __future__ import annotations

import copy
import json
from pathlib import Path

from agent_py_agent.agent.backends.tool_schema import (
    _prune_unreachable_defs,
    tool_model_spec_to_input_schema,
)
from agent_py_agent.agent.tooling.input_schema import validate_tool_input
from agent_py_agent.agent.tooling.models import ToolModelSpec
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.workflows import WorkflowEngine
from agent_py_agent.agent.workflows.models import StepExecutionRecord, WorkflowRunRecord
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore


def _write_skill(owner_home: Path, name: str) -> None:
    path = owner_home / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: fixture\n---\n按规范步骤分析。\n", encoding="utf-8")


def _sample_descriptor(asset_id: str, kind: str) -> dict[str, object]:
    return {
        "id": asset_id,
        "kind": kind,
        "name": f"{asset_id}-名称",
        "access_targets": [],
        "data_sources": [],
        "credential_refs": [],
        "io_contract": {"inputs": ["number"], "outputs": ["value"]},
    }


def _register_script(scripts_tool: ScriptsTool, script_id: str, code: str) -> None:
    outcome = scripts_tool.execute(
        {
            "action": "register", "effects": "external", "description": "测试描述",
            "script_id": script_id,
            "descriptor": _sample_descriptor(script_id, "script"),
            "code": code,
        }
    )
    assert outcome.ok, outcome.output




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








