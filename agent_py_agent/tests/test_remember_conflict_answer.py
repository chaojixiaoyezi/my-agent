"""从 remember 回执原样提交更正，仍走正式范围、证据和版本检查。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.memory_tool import RememberTool
from agent_py_agent.agent.conversation.learning_source import user_dialogue_projection
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_store.recall import MemoryRecallScope
from agent_py_agent.agent.settings import AgentConfig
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
    assert call == dict(operation, action="replace", entry_id=record.entry_id, version=record.version)
    assert validate_tool_input(call, tool.model_spec.input_schema).ok
    assert tool.agent.memory.read_ids([record.entry_id])[0] == record
    updated = json.loads(tool.execute(call).output)
    assert updated["saved"], updated
    saved, = tool.agent.memory.read_ids([record.entry_id])
    assert saved.version == record.version + 1 and saved.content == operation["content"]


@pytest.mark.parametrize("boundary", ["task_local", "control_plane", "scope"])
def test_conflict_never_projects_hidden_entry(tmp_path, boundary):
    tool, record, operation = _conflict(tmp_path)
    if boundary == "scope":
        tool.agent._current_run_params.memory_recall_scope = MemoryRecallScope(())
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


def test_feishu_same_subject_resolves_only_inside_callers_home(tmp_path):
    for owner in ("ou_first", "ou_second"):
        agent = SimpleAgent(AgentConfig(
            my_agent_home=str(tmp_path / "home"), model_backend="echo", my_agent_owner_provider="feishu",
            my_agent_owner_kind="user", my_agent_owner_id=owner, prompt_files=[]), tmp_path / owner)
        try:
            thread = agent.conversation_store.threads.get_or_create({
                "owner_id": owner, "canonical_user_id": owner, "channel": "feishu",
                "channel_user_id": owner, "channel_conversation_id": "chat-" + owner,
                "learning_source": user_dialogue_projection(),
            })
            tool = RememberTool(agent)
            original = "当前使用的目录是 " + owner
            for request_id, text in (("old", original), ("new", "请更正为共享资料目录")):
                agent.conversation_store.messages.append({
                    "thread_id": thread.thread_id, "role": "user", "content": text,
                    "metadata": {"gateway_request_id": request_id}})
                agent._current_run_params = SimpleNamespace(
                    request_id=request_id, run_id="run-" + request_id, task_id="task-" + request_id,
                    task_attributes={"conversation_thread_id": thread.thread_id},
                    memory_recall_scope=MemoryRecallScope.from_runtime())
                answer = json.loads(tool.execute({"content": text, "origin": "user_explicit",
                                                  "subject_key": "workspace.directory"}).output)
                if request_id == "old":
                    assert answer["saved"]
                else:
                    receipt, = answer["results"]
                    assert receipt["conflicting_entry"]["content"] == original
                    assert json.loads(tool.execute(receipt["next_call"]).output)["saved"]
        finally:
            agent.tools.close_mcp_clients()


def test_older_suggestion_cannot_overwrite_an_intervening_correction(tmp_path):
    tool, original, operation = _conflict(tmp_path)
    receipt, = json.loads(tool.execute(operation).output)["results"]
    previous_call = receipt["next_call"]
    request = tool.agent._current_run_params
    previous_request = request.request_id
    request.request_id = "newer-correction"
    newer = "这是刚刚再次更正的新编号"
    tool.agent.conversation_store.messages.append({
        "thread_id": request.task_attributes["conversation_thread_id"], "role": "user", "content": newer,
        "metadata": {"gateway_request_id": request.request_id}})
    fresh = tool.execute(dict(operation, action="replace", entry_id=original.entry_id, content=newer))
    assert json.loads(fresh.output)["saved"], fresh.output
    latest, = tool.agent.memory.read_ids([original.entry_id])
    assert latest.content == newer and latest.version == original.version + 1
    request.request_id = previous_request
    refused = tool.execute(previous_call)
    assert tool.agent.memory.read_ids([original.entry_id]) == [latest], refused.output
    assert previous_call["version"] == receipt["conflicting_entry"]["version"] == original.version
    assert not refused.ok and refused.error_code == "MEMORY_VERSION_CONFLICT"
    assert refused.effect_outcome == "not_started" and "期间有更新" in refused.output
    assert "保留" in refused.output and '"action":"list"' in refused.next_action


def test_version_guard_after_visibility_and_before_observation(tmp_path):
    tool, record, operation = _conflict(tmp_path)
    args = dict(operation, action="replace", entry_id=record.entry_id)
    for invalid in [True, None, 0, 1.0, "1", 1 << 63]:
        refused = tool.execute(dict(args, version=invalid))
        assert refused.error_code == "TOOL_INVALID_ARGUMENTS" and refused.effect_outcome == "not_started"
    for invalid in [dict(operation, version=1), dict(args, version=1, verdict="wrong"), dict(args, note="说明")]:
        assert tool.execute(invalid).error_code == "TOOL_INVALID_ARGUMENTS"
    tool.agent._current_run_params.memory_recall_scope = MemoryRecallScope(())
    hidden = tool.execute(dict(args, version=record.version + 1))
    absent = tool.execute(dict(args, version=record.version + 1, entry_id="absent"))
    assert hidden.output == absent.output and hidden.error_code == absent.error_code != "MEMORY_VERSION_CONFLICT"
    assert tool.agent.memory.all() == [record]


def test_version_change_after_observation_preserves_newer_value(tmp_path, monkeypatch):
    tool, record, operation = _conflict(tmp_path)
    receipt, = json.loads(tool.execute(operation).output)["results"]
    observe = tool.agent.memory_candidates.observe_many

    def race(observations):
        assert observations[0].target_entry_version == receipt["conflicting_entry"]["version"]
        saved = observe(observations)
        tool.agent.memory.apply_batch([{"action": "replace", "entry_id": record.entry_id,
                                        "content": "其他会话的新编号", "expected_version": record.version}])
        return saved

    monkeypatch.setattr(tool.agent.memory_candidates, "observe_many", race)
    refusal = json.loads(tool.execute(receipt["next_call"]).output)
    assert not refusal["saved"] and not refusal["active_memory_changed"]
    assert "期间有更新" in refusal["hint"] and "保留" in refusal["hint"]
    assert tool.agent.memory.read_ids([record.entry_id])[0].content == "其他会话的新编号"
