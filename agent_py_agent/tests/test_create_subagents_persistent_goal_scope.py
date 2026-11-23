"""S1-6（V2-W6）：persistent_goal 的工具范围在任何 run 物化之前按物化时的同一解析预校验。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.agent_core.orchestration.create_constraints import resolve_create_run
from agent_py_agent.agent.agent_core.orchestration.create_policy import create_run_params
from agent_py_agent.agent.agent_core.orchestration.tool_grants import subagent_allowed_tools
from agent_py_agent.agent.agent_core.orchestration_tools import (
    PreparedSubagentCreation,
    _prepare_create_subagents,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig


@pytest.fixture
def agent(tmp_path):
    return SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path)


def _runs(agent):
    return list(agent.subagents.list_runs())


def _materialize_and_read_goal(agent, prepared):
    task = resolve_create_run(agent.subagents, prepared.task_params[0]).task
    return agent.conversation_store.goals.load(task.agent_thread_id, task_id=task.id)


@pytest.mark.parametrize("narrowing", [
    {"delegation_constraints": {"permitted_tools": ["read_file"]}},
    {"role": "reviewer"},
])
def test_scope_without_goal_tools_is_refused_before_any_run(agent, narrowing):
    outcome = _prepare_create_subagents(agent, {"items": [
        {"goal": "顺手看一眼", "allowed_tools": ["read_file"]},
        {"goal": "整理发布清单", "persistent_goal": "整理完发布清单并汇报", **narrowing},
    ]})
    assert not isinstance(outcome, PreparedSubagentCreation)
    assert not outcome.ok and outcome.error_code == "TOOL_INVALID_ARGUMENTS"
    assert outcome.effect_outcome == "not_started"
    assert outcome.output.startswith("第 2 项带 persistent_goal") and "get_goal、update_goal" in outcome.output
    assert _runs(agent) == []


def test_explicit_scope_with_goal_tools_seeds_the_goal(agent):
    prepared = _prepare_create_subagents(agent, {"items": [{
        "goal": "整理发布清单", "persistent_goal": "整理完发布清单并汇报",
        "allowed_tools": ["read_file", "get_goal", "update_goal"],
    }]})
    assert isinstance(prepared, PreparedSubagentCreation)
    goal = _materialize_and_read_goal(agent, prepared)
    assert goal is not None and goal.objective == "整理完发布清单并汇报"


def test_without_persistent_goal_the_scope_is_not_checked(agent):
    prepared = _prepare_create_subagents(agent, {"items": [{
        "goal": "整理发布清单", "delegation_constraints": {"permitted_tools": ["read_file"]},
    }]})
    assert isinstance(prepared, PreparedSubagentCreation)


@pytest.mark.parametrize("role", ["worker", "reviewer"])
def test_inherited_scope_check_matches_materialization(agent, role):
    item = {"goal": "整理发布清单", "persistent_goal": "整理完发布清单并汇报", "role": role}
    resolved = create_run_params(agent, item, item["goal"], subagent_allowed_tools(item))
    granted = {"get_goal", "update_goal"}.issubset(set(resolved.allowed_tools or []))
    outcome = _prepare_create_subagents(agent, {"items": [item]})
    assert isinstance(outcome, PreparedSubagentCreation) is granted
    if granted:
        assert _materialize_and_read_goal(agent, outcome) is not None
    else:
        assert outcome.effect_outcome == "not_started" and _runs(agent) == []
