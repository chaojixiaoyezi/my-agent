"""从 remember 回执原样提交更正，仍走正式范围、证据和版本检查。"""
import json

import pytest

from agent_py_agent.agent.capability.memory_tool import RememberTool
from agent_py_agent.agent.memory_store.recall import MemoryRecallScope
from agent_py_agent.agent.tooling.input_schema import validate_tool_input
from agent_py_agent.tests.test_memory_tool import _agent_with_current_user


def _conflict(tmp_path):
    old = "当前编号是旧值，" + "甲" * 80 + "超出预览"
    agent = _agent_with_current_user(tmp_path, old)
    tool = RememberTool(agent)
    fields = {"action": "add", "origin": "user_explicit", "subject_key": "account.number",
              "kind": "fact", "tags": ["编号"]}
    assert json.loads(tool.execute(dict(fields, content=old)).output)["saved"]
    record, = agent.memory.all()
    request = agent._current_run_params
    request.request_id = "correction"
    new = '本次编号为“新值”\n取代旧值'
    agent.conversation_store.messages.append({
        "thread_id": request.task_attributes["conversation_thread_id"], "role": "user",
        "content": new, "metadata": {"gateway_request_id": request.request_id}})
    return tool, record, dict(fields, content=new)


@pytest.mark.parametrize("batch", [False, True])
def test_conflict_answer_is_a_complete_visible_replace(tmp_path, batch):
    tool, record, operation = _conflict(tmp_path)
    params = {"action": "batch", "operations": [
        dict(operation, content="另一件事", subject_key="account.other"), operation]} if batch else operation
    answer = json.loads(tool.execute(params).output)
    assert answer["saved"] is False and answer["active_memory_changed"] is batch
    result = answer["results"][-1]
    assert result["reason_code"] == "SUBJECT_SCOPE_CONFLICT_REQUIRES_REPLACE"
    assert result["conflicting_entry"] == {"entry_id": record.entry_id, "version": record.version,
                                           "content": record.content[:80]}
    assert "超出预览" not in str(answer)
    assert "用户这次说的是更正，就马上照这个再调一次；不是更正就如实告诉用户没记上" in answer["hint"]
    assert "reason_code" not in answer["hint"]
    call = result["next_call"]
    assert call == dict(operation, action="replace", entry_id=record.entry_id)
    assert validate_tool_input(call, tool.model_spec.input_schema).ok
    assert tool.agent.memory.read_ids([record.entry_id])[0] == record
    updated = json.loads(tool.execute(call).output)
    assert updated["saved"], updated
    saved, = tool.agent.memory.read_ids([record.entry_id])
    assert saved.version == record.version + 1 and saved.content == operation["content"]


@pytest.mark.parametrize("boundary", ["task_local", "control_plane", "scope"])
def test_conflict_never_projects_hidden_entry(tmp_path, monkeypatch, boundary):
    tool, record, operation = _conflict(tmp_path)
    if boundary == "scope":
        monkeypatch.setattr("agent_py_agent.agent.capability.memory_tool.model_long_term_scope",
                            lambda agent, memory, frozen_only: MemoryRecallScope(()))
    else:
        tool.agent._current_run_params.context_scope = boundary
    answer = tool.execute(operation).output
    assert "SUBJECT_SCOPE_CONFLICT_REQUIRES_REPLACE" in answer
    assert record.entry_id not in answer and record.content[:10] not in answer
    assert "next_call" not in answer and "conflicting_entry" not in answer


def test_missing_subject_does_not_merge_by_text(tmp_path):
    tool, record, operation = _conflict(tmp_path)
    operation.pop("subject_key")
    outcome = tool.execute(operation)
    assert not outcome.ok and outcome.effect_outcome == "not_started"
    assert '{"action":"list"}' in outcome.next_action
    assert tool.agent.memory.all() == [record]


def test_conflict_replay_and_missing_evidence(tmp_path):
    tool, record, operation = _conflict(tmp_path)
    first = json.loads(tool.execute(operation).output)["results"][0]
    repeated = json.loads(tool.execute(operation).output)["results"][0]
    assert repeated["next_call"] == first["next_call"]
    tool.agent._current_run_params.request_id = "no-such-evidence"
    blocked = json.loads(tool.execute(repeated["next_call"]).output)
    assert not blocked["saved"] and blocked["required_repairs"]
    assert tool.agent.memory.all() == [record]
