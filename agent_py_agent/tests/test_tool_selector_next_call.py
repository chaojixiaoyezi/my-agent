"""参数形状合法但缺少目标时，回执给出可核对的调用。"""
import json

import pytest

from agent_py_agent.agent.agent_core.orchestration.tools.cancel import CancelSubagentsTool
from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.capability.skill_search_tool import SkillSearchTool
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.input_schema import validate_tool_input
from agent_py_agent.tests.test_scoped_tool_schema_detail import _invoke


@pytest.fixture(params=["local", "feishu"])
def agent(tmp_path, request):
    owner = {} if request.param == "local" else {
        "my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user", "my_agent_owner_id": "test-selector",
    }
    runtime = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                      my_agent_home=str(tmp_path / "home"), **owner), tmp_path / "ws")
    try:
        yield runtime
    finally:
        runtime.tools.close_mcp_clients()


def _params(text, name):
    marker = name + "("
    assert marker in text, text
    return json.JSONDecoder().raw_decode(text.split(marker, 1)[1])[0]


def test_discovery_returns_a_permitted_call(agent):
    for grants, action in [(["tool_search:catalog"], "catalog"), (["tool_search", "tool_search:search"], "search")]:
        snapshot = agent.tools.runtime_snapshot(run_id="discovery", allowed_tools=grants)
        args = {"action": "catalog", "query": "not-for-output"} if action == "catalog" else {}
        refused = _invoke(agent, snapshot, "tool_search", args)
        assert not refused.ok and refused.effect_outcome == "not_started"
        hint = refused.metadata["next_action"]
        assert "not-for-output" not in hint
        call = _params(hint, "tool_search")
        assert call.get("action", "search") == action
        result = _invoke(agent, snapshot, "tool_search", call, call_id="read")
        assert result.ok, result.output


def test_missing_skill_selector(agent):
    refused = SkillSearchTool(agent).execute({"action": "get"})
    assert refused.effect_outcome == "not_started"
    call = _params(refused.next_action, "self_map")
    assert call == {"section": "skills"}
    snapshot = agent.tools.runtime_snapshot(run_id="skills")
    result = _invoke(agent, snapshot, "self_map", call)
    assert result.ok, result.output


def test_missing_child_id_does_not_suggest_private_fields(agent):
    outcome = CancelSubagentsTool(agent).execute({})
    assert outcome.effect_outcome == "not_started"
    assert "root_id" not in outcome.output and "status" not in outcome.output
    assert _params(outcome.next_action, "list_agents") == {}
    snapshot = agent.tools.runtime_snapshot(run_id="children")
    assert validate_tool_input({}, snapshot.runtime("list_agents").model_spec.input_schema).ok


def test_empty_goal_gives_batch_example_without_echo(agent):
    tool = CreateSubagentsTool(agent)
    outcome = tool.execute({"items": [{"goal": "not-for-output"}, {"goal": " "}]})
    assert outcome.effect_outcome == "not_started" and "items[1]" in outcome.output
    assert "not-for-output" not in outcome.next_action and "示例" in outcome.next_action
    example = _params(outcome.next_action, "create_subagents")
    assert validate_tool_input(example, tool.model_spec.input_schema).ok
    assert example["items"][0]["goal"].strip()
