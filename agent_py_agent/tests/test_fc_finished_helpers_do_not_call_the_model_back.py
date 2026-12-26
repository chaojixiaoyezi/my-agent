"""子代理都办完了、主代理也写好了答复：宿主自己把清单勾掉，答复原样送出，不再把模型叫回去改清单。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop import response_decision as decisions
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.task_progress import (
    read_task_progress,
    with_task_progress_display_plan,
    write_task_progress,
)
from agent_py_agent.tests.test_response_decision_native_tool_use import _agent, _params

ANSWER = "两个结果：10858，9293。"


# 函数用途: 照派工时的样子登记清单：每个子代理一条，另加主代理自己的条目；子代理的终态写在它自己的记录里。
def _turn(tmp_path, helpers, own=()):
    agent, params = _agent(tmp_path), _params()
    agent.config = AgentConfig()
    task_root = tmp_path / "runs" / "task"
    params.task_attributes.update(run_workspace={"task_root": str(task_root)})
    agent._current_run_params = params
    items = [{"id": name, "title": name, "status": "in_progress"} for name in helpers]
    items += [{"id": name, "title": name, "status": "in_progress"} for name in own]
    write_task_progress(tmp_path, "run-1", with_task_progress_display_plan(
        {"items": items}, generation_id="req-1", item_ids=[row["id"] for row in items]))
    for name, (status, covers) in helpers.items():
        state = task_root / "work" / "agents" / name / "canonical_state.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"id": name, "parent_id": "run-1", "root_id": "run-1", "status": status,
                                     "attributes": {"covers": list(covers)}}), encoding="utf-8")
    decided = decisions.tool_loop_response_decision(decisions.ToolLoopResponseDecisionRequest(
        agent, params, ModelResponse(text=ANSWER, backend="fake", stop_reason="stop"), decisions.ToolLoopRepairCounters()))
    return decided, params, {row["id"]: row["status"] for row in read_task_progress(tmp_path, "run-1")["items"]}


@pytest.mark.parametrize(("helpers", "own"), [
    ({"subagent-a": ("DONE", ()), "subagent-b": ("DONE", ())}, ()),
    ({"subagent-a": ("DONE", ("step-1",)), "subagent-b": ("CANCELLED", ())}, ("step-1",)),
], ids=["all done", "covers and cancelled"])
def test_the_written_answer_goes_out_when_every_helper_is_finished(tmp_path, helpers, own):
    decided, params, left = _turn(tmp_path, helpers, own)
    assert (decided.action, decided.response.text) == ("break", ANSWER)
    assert params.tool_context == []
    assert not {"pending", "in_progress"} & set(left.values())


@pytest.mark.parametrize(("helpers", "own"), [
    ({"subagent-a": ("DONE", ()), "subagent-b": ("RUNNING", ())}, ()),
    ({"subagent-a": ("DONE", ())}, ("step-1",)),
], ids=["one still running", "own step open"])
def test_open_work_still_calls_the_model_back_and_says_the_text_was_not_sent(tmp_path, helpers, own):
    decided, params, left = _turn(tmp_path, helpers, own)
    assert decided.action == "continue" and left["subagent-a"] == "done"
    told, = params.tool_context
    assert told.startswith("[task-progress-continue 1]") and "还没有作为答复发给用户" in told and "完整答复" in told


def test_a_closed_list_is_not_looked_at_again(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration import dispatch_progress_seed

    looked = SimpleNamespace(count=0)
    monkeypatch.setattr(dispatch_progress_seed, "_canonical_child_rows", lambda *_a, **_k: looked.__setattr__("count", looked.count + 1) or {})
    decided, _, _ = _turn(tmp_path, {})
    assert decided.action == "break" and looked.count == 0
