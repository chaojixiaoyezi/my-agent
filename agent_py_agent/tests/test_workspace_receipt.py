"""回执不能成为工作工具新的拒绝条件。"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import task_promotion
from agent_py_agent.agent.conversation.authority import CONVERSATION_WORKSPACE_TASK_ID_ATTR
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_tool_turn_workspace import _promote, _question


@pytest.mark.parametrize("kind", ["main", "user"])
def test_optional_receipt_never_changes_promotion(tmp_path, monkeypatch, kind):
    env = _question(tmp_path, kind)
    full = task_promotion.promote_current_conversation_task
    visits = []

    def promoted(agent):
        link = full(agent)
        visits.append(link)
        return link

    monkeypatch.setattr(task_promotion, "promote_current_conversation_task", promoted)
    for failure in (FileNotFoundError("缺件"), ValueError("旧格式"), TypeError("不支持"),
                    PermissionError("不可读"), RecursionError("过深"), OverflowError("尺寸"),
                    sqlite3.OperationalError("database is locked"), DataCorruptionError("记录损坏")):
        assert _promote(env).task_id == env.task
        assert _promote(env) is True
        visits.clear()

        def unavailable(*args):
            raise failure

        with monkeypatch.context() as patch:
            patch.setattr(task_promotion, "_work_versions", unavailable)
            for attempt in range(2):
                link = _promote(env)
                assert link is visits[attempt] and link.task_id == env.task
                assert env.params.work_tool_binding is None
        assert len(visits) == 2
    for check in ("_active_binding", "_current_workspace"):
        with monkeypatch.context() as patch:
            patch.setattr(task_promotion, check, lambda *args: False)
            assert _promote(env).task_id == env.task
            assert env.params.work_tool_binding is None


@pytest.mark.parametrize("kind", ["main", "user"])
def test_changed_or_missing_projection_uses_original_promotion(tmp_path, monkeypatch, kind):
    env = _question(tmp_path, kind)
    link = _promote(env)
    state = Path(link.task_path) / "work/state.json"
    original = state.read_bytes()
    full = task_promotion.promote_current_conversation_task
    visits = []

    def promoted(agent):
        link = full(agent)
        visits.append(link)
        return link

    monkeypatch.setattr(task_promotion, "promote_current_conversation_task", promoted)
    state.unlink()
    assert _promote(env) is visits[-1]
    assert json.loads(state.read_bytes())["task_id"] == env.task
    state.write_bytes(b"{")
    for _ in range(2):
        assert _promote(env) is visits[-1]
        assert state.read_bytes() == b"{" and env.params.work_tool_binding is None
    state.write_bytes(original)
    assert _promote(env) is visits[-1] and _promote(env) is True
    assert len(visits) == 4


@pytest.mark.parametrize("kind", ["main", "user"])
def test_resume_interrupted_active_goal_refreshes_identity(tmp_path, kind):
    env = _question(tmp_path, kind)
    first = _promote(env)
    goal = env.store.goals.create({"thread_id": env.thread, "objective": "继续整理", "task_id": env.task})
    assert env.store.tasks.update_status({"task_id": env.task, "status": "interrupted"}).status == "interrupted"
    attrs = {"conversation_thread_id": env.thread, "conversation_task_id": env.task,
             CONVERSATION_WORKSPACE_TASK_ID_ATTR: env.task, "thread_goal_id": goal.goal_id}
    env.params = replace(env.params, request_id="next-message", run_id="next-run", task_attributes=attrs)
    env.agent._current_run_params = env.params
    second = _promote(env)
    assert second is not None and second.task_id == first.task_id and second.task_path == first.task_path
    work = Path(first.task_path) / "work"
    identity = json.loads((work / "run_workspace.json").read_bytes())
    state = json.loads((work / "state.json").read_bytes())
    assert identity["request_id"] == "next-message"
    assert identity["run_id"] == state["primary_run_id"] == "next-run"
    assert _promote(env) is True
