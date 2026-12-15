from __future__ import annotations

import json
from pathlib import Path

import pytest

# 防回归：核心工具直接声明唯一精确 ToolModelSpec.input_schema。
# provider 与运行时读取同一份快照，不再从旧参数描述字段推导第二套结构。


@pytest.mark.parametrize("owner", [
    pytest.param({}, id="local-main"),
    pytest.param({"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user",
                  "my_agent_owner_id": "workspace-reader"}, id="feishu-user"),
])
def test_workspace_session_guidance_and_deferred_step_details(tmp_path, owner):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests._tool_runtime_harness import canonical_test_call

    agent = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                    my_agent_home=str(tmp_path / "home"), **owner), tmp_path / "ws")
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="workspace-details")
        visible = {spec.name: spec.description for spec in agent.tools.model_visible_specs(runtime_snapshot=snapshot)}
        assert "tool_program" not in visible
        request = {"name": "tool_program", "pointer": "/properties/steps"}
        call = canonical_test_call(snapshot, "tool_search", {"schema_request": request})
        result = agent.tools.execute_tool(call, runtime_snapshot=snapshot, write_boundary=None).result
        assert result.ok, result.output
        page = json.loads(result.output)["tool_schema_detail"]
        field = json.loads(page["fragment"])
        assert field == snapshot.runtime("tool_program").model_spec.input_schema["properties"]["steps"]
        assert all(key in field["description"] for key in ("$ref", "item#", "foreach", "when", "calls", "project"))
        assert all(key in visible["run_command"] for key in ("run_in_background", "process_session", "terminal_session"))
    finally:
        agent.tools.close_mcp_clients()


def test_search_text_numeric_and_bool_params_precise():
    from agent_py_agent.agent.tooling._filesystem_search import build_search_text_model_spec

    spec = build_search_text_model_spec()
    p = spec.input_schema["properties"]
    assert p["limit"]["type"] == "integer"
    assert p["offset"]["type"] == "integer"
    assert p["context"]["type"] == "integer"
    assert p["literal"]["type"] == "boolean"
    assert p["literal"]["default"] is False
    assert p["ignore_case"]["type"] == "boolean"
    assert p["include_ignored"]["type"] == "boolean"
    assert "在本地工作区搜正则" in spec.description
    assert "原文用 literal=true" in spec.description
    assert any("互联网" in hint and "语义答案" in hint and "本工具只搜本地文件" in hint
               for hint in spec.hints.avoid_when)
    assert "ripgrep 正则语义" in p["query"]["description"]


def test_run_command_timeout_and_background_precise():
    from agent_py_agent.agent.tooling.shell import _build_shell_tool_model_spec

    schema = _build_shell_tool_model_spec("normal", 120, 4000).input_schema
    p = schema["properties"]
    assert p["timeout"]["type"] == "integer"
    assert p["run_in_background"]["type"] == "boolean"
    assert p["command"]["type"] == "string"
    assert schema["required"] == ["command"]


def test_read_file_line_and_char_params_integer():
    from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool

    schema = ReadFileTool(Path("/tmp"), 100000).model_spec.input_schema
    p = schema["properties"]
    for key in ("start_line", "end_line", "offset", "max_chars"):
        assert p[key]["type"] == "integer", key
    assert p["path"]["type"] == "string"
    assert schema["required"] == ["path"]


def test_write_file_mode_is_enum():
    from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool

    schema = WriteFileTool(Path("/tmp")).model_spec.input_schema
    assert schema["properties"]["mode"]["enum"] == ["overwrite", "append"]
    assert schema["required"] == ["path"]


def test_list_files_numeric_and_bool_params_precise():
    from agent_py_agent.agent.tooling._filesystem_list import build_list_files_model_spec

    p = build_list_files_model_spec().input_schema["properties"]
    assert p["recursive"]["type"] == "boolean"
    assert p["limit"]["type"] == "integer"
    assert p["max_depth"]["type"] == "integer"
    assert p["include_ignored"]["type"] == "boolean"


def test_find_files_params_precise_and_required_pattern():
    from agent_py_agent.agent.tooling._filesystem_find import FindFilesTool

    schema = FindFilesTool(Path("/tmp"), 100).model_spec.input_schema
    p = schema["properties"]
    assert p["limit"]["type"] == "integer"
    assert p["offset"]["type"] == "integer"
    assert p["include_ignored"]["type"] == "boolean"
    assert schema["required"] == ["pattern"]


def test_controlled_exec_apply_boolean_command_stays_string():
    from agent_py_agent.agent.tooling.controlled_exec import ControlledExecTool

    p = ControlledExecTool.model_spec.input_schema["properties"]
    assert p["apply"]["type"] == "boolean"
    assert p["command"]["anyOf"] == [
        {"type": "string"},
        {"type": "array", "items": {"type": "string"}, "minItems": 1},
    ]
