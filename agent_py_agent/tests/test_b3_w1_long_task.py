"""普通工具回合按精确 Todo 代次续跑，原后台交接保留控制。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_ir_guidance import unforwarded_runtime_guidance
from agent_py_agent.agent.agent_core.tool_loop import response_decision as decisions
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.parameter_registry import parameter_registry
from agent_py_agent.agent.task_progress import with_task_progress_display_plan, write_task_progress
from agent_py_agent.tests.test_response_decision_native_tool_use import _agent, _params


def _plan(root, statuses, *, generation="req-1", ledger="run-1"):
    ids = [f"item-{index}" for index, _ in enumerate(statuses)]
    write_task_progress(root, ledger, with_task_progress_display_plan({"items": [
        {"id": item_id, "title": item_id, "status": state}
        for item_id, state in zip(ids, statuses, strict=True)
    ]}, generation_id=generation, item_ids=ids))


def _decide(agent, params, counters=None, *, text="进度更新", stop="stop"):
    return decisions.tool_loop_response_decision(decisions.ToolLoopResponseDecisionRequest(
        agent, params, ModelResponse(text=text, backend="fake", stop_reason=stop),
        counters or decisions.ToolLoopRepairCounters(),
    ))


@pytest.mark.parametrize(("statuses", "generation", "action"), [
    (None, "req-1", "break"),
    (["pending"], "old-request", "break"),
    (["blocked", "done"], "req-1", "break"),
    (["done", "in_progress"], "req-1", "continue"),
])
def test_current_structured_plan_controls_plain_stop(tmp_path, statuses, generation, action):
    agent = _agent(tmp_path)
    agent.config = AgentConfig()
    params = _params()
    if statuses is not None:
        _plan(tmp_path, statuses, generation=generation)
    assert _decide(agent, params, text="pending in_progress blocked").action == action


def test_budget_is_bounded_and_unique_for_native_tail(tmp_path):
    agent = _agent(tmp_path)
    agent.config = AgentConfig()
    params = _params()
    params.tool_context.append("[tool-record retained original]")
    _plan(tmp_path, ["pending"])
    counters = decisions.ToolLoopRepairCounters()
    seen = set()
    key = "task_progress_auto_continue_max_retries"
    spec = parameter_registry()[key]
    assert (spec.default, spec.effect, spec.writable) == (3, "immediate", True)
    for index in range(1, spec.default + 1):
        result = _decide(agent, params, counters)
        assert result.action == "continue"
        counters = result.counters
        assert counters.task_progress_auto_continuations == index
        assert unforwarded_runtime_guidance(params.tool_context, seen) == [params.tool_context[-1]]
    result = _decide(agent, params, counters)
    assert result.action == "break"
    assert result.response.text == "进度更新"
    assert params.tool_context[0] == "[tool-record retained original]"
    agent.config.task_progress_auto_continue_max_retries = 0
    assert _decide(agent, params).action == "break"


def test_active_scoped_subagent_allows_stop(tmp_path, monkeypatch):
    from agent_py_agent.agent.subagents import manager

    agent = _agent(tmp_path)
    agent.config = AgentConfig()
    params = _params()
    _plan(tmp_path, ["pending"])
    index = SimpleNamespace(active_counts=lambda scopes, request: (4, int("task-1" in scopes and request == "req-1")))
    monkeypatch.setattr(manager, "creation_run_index", lambda *_args, **_kwargs: index)
    assert _decide(agent, params).action == "break"


@pytest.mark.parametrize(("task_id", "record_thread", "stopped", "waiting"), [
    ("task-1", "thread-1", False, True),
    ("previous-task", "thread-1", False, False),
    ("task-1", "thread-2", False, False),
    ("task-1", "thread-1", True, False),
])
def test_process_wake_guard_requires_current_task_thread_and_live_wake(tmp_path, monkeypatch, task_id, record_thread, stopped, waiting):
    from agent_py_agent.agent.tooling import process_session_store

    agent = _agent(tmp_path)
    agent.config = AgentConfig()
    agent.home_paths = SimpleNamespace(owner_home_dir=tmp_path)
    agent.conversation_store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path / "conversations"))
    params = _params()
    params.task_attributes.update(conversation_thread_id="thread-1", conversation_task_id=task_id)
    _plan(tmp_path, ["in_progress"], ledger=task_id)
    record = {
        "status": "running", "stop_requested": stopped,
        "completion_target": {"store_root": str(agent.conversation_store.storage.root),
                              "thread_id": record_thread, "task_id": task_id},
    }
    monkeypatch.setattr(process_session_store.ProcessSessionStore, "list_pending_completion_records_report",
                        lambda *_args, **_kwargs: SimpleNamespace(records=[record], load_errors=[]))
    assert _decide(agent, params).action == ("break" if waiting else "continue")


def test_complete_generation_membership_beyond_ui_page(tmp_path):
    from agent_py_agent.agent.task_progress import (
        read_task_progress,
        rebind_task_progress_display_plan,
        task_progress_display_items,
    )

    agent = _agent(tmp_path)
    agent.config = AgentConfig()
    params = _params()
    _plan(tmp_path, ["done"] * 128 + ["pending"])
    assert len(task_progress_display_items(read_task_progress(tmp_path, "run-1"))) == 128
    rebind = rebind_task_progress_display_plan(tmp_path, "run-1", "task-1", generation_id="req-1")
    assert rebind["status"] == "moved" and len(rebind["item_ids"]) == 129
    params.task_attributes.update(conversation_thread_id="thread-1", conversation_task_id="task-1")
    assert _decide(agent, params).action == "continue"
    _plan(tmp_path, ["done"], generation="fresh-request", ledger="task-1")
    assert _decide(agent, params).action == "break"
