"""经真实派工协议核验空模型、父会话授权与子线程来源；夹具不启动外部执行。"""

import json

import pytest

from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.settings.thread_model_selection import thread_model_profile_id
from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call
from agent_py_agent.tests.test_decision_settings import patch
from agent_py_agent.tests.test_decision_subagent import prepared as prepared


@pytest.fixture
def dispatch(prepared, tmp_path):
    agent, profiles, _ = prepared
    patch(agent, {"enabled": False})
    parent = agent._current_run_params.task_attributes["conversation_thread_id"]

    def invoke(version, arguments):
        return execute_canonical_test_call(
            tmp_path, tools={"create_subagents": CreateSubagentsTool(agent)},
            tool_name="create_subagents", arguments=arguments, run_id="request",
            trusted_run_context={"tool_input_version": version},
        ).result

    return agent, parent, profiles, invoke


def child_selections(agent, result):
    assert result.ok, result.output
    selections = []
    for run_id in json.loads(result.output)["created_run_ids"]:
        task = agent.subagents.load(run_id)
        thread = agent.conversation_store.threads.require(task.agent_thread_id)
        assert task.attributes["host_model_profile.v1"]["profile_id"] == thread.model_profile_id
        selections.append((thread.model_profile_id, thread.model_selection_source))
    return selections


@pytest.mark.parametrize("version", [1, 2])
def test_dispatch_empty_model_inherits_pinned_parent(dispatch, version):
    agent, parent, (selected, _), invoke = dispatch
    thread_model_profile_id(agent, parent, select=selected)
    items = [{"goal": "核对甲"}, {"goal": "核对乙", "model": ""}, {"goal": "核对丙", "model": None}]
    assert child_selections(agent, invoke(version, {"items": items})) == [(selected, "inherited")] * 3


@pytest.mark.parametrize("empty", [None, ""])
def test_v1_single_empty_top_level_model(dispatch, empty):
    agent, parent, (selected, _), invoke = dispatch
    thread_model_profile_id(agent, parent, select=selected)
    result = invoke(1, {"goal": "复核单项", "model": empty})
    assert child_selections(agent, result) == [(selected, "inherited")]


def test_v1_default_and_per_item_explicit_selection(dispatch):
    agent, _, (small, large), invoke = dispatch
    result = invoke(1, {"model": small, "items": [
        {"goal": "核对甲", "model": ""}, {"goal": "核对乙", "model": None},
        {"goal": "核对丙", "model": "large"},
    ]})
    assert child_selections(agent, result) == [(small, "explicit"), (small, "explicit"), (large, "explicit")]


def test_v2_explicit_selection_in_open_parent(dispatch):
    agent, _, (_, large), invoke = dispatch
    result = invoke(2, {"items": [{"goal": "核对显式选模", "model": "large"}]})
    assert child_selections(agent, result) == [(large, "explicit")]


def test_pinned_parent_denies_cross_profile_before_creating_any_child(dispatch):
    agent, parent, (selected, other), invoke = dispatch
    thread_model_profile_id(agent, parent, select=selected)
    result = invoke(2, {"items": [{"goal": "核对甲"}, {"goal": "核对乙", "model": other}]})
    assert not result.ok and result.reported_error_code == "TOOL_PERMISSION_DENIED", result.output
    assert result.effect_outcome == "not_started", result.output
    assert not agent.subagents.list_runs()


def test_pinned_parent_can_dispatch_explicitly_authorized_profile(dispatch):
    agent, parent, (selected, other), invoke = dispatch
    thread_model_profile_id(agent, parent, select=selected)
    patch(agent, {"points.subagent_model.candidate_profile_ids": [other]})
    result = invoke(2, {"items": [{"goal": "核对已授权的模型", "model": other}]})
    assert child_selections(agent, result) == [(other, "explicit")]


def test_disabled_profile_excluded_from_dispatch_error_suggestions(dispatch):
    agent, _, (live, stale), invoke = dispatch
    execute_model_profile_operation(agent, "save_model", {"profile_id": stale, "editing": True,
                                                         "profile": {"enabled": False}})
    result = invoke(2, {"items": [{"goal": "核对不可用的模型", "model": "large"}]})
    assert not result.ok and result.reported_error_code == "TOOL_INVALID_ARGUMENTS", result.output
    assert result.effect_outcome == "not_started" and not agent.subagents.list_runs()
    assert live in result.output and stale not in result.output
