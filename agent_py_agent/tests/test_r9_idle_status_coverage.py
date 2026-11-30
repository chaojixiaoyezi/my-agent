"""会话状态使用已提交的子代终态，保留各自的身份校验。"""

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post


@pytest.mark.parametrize("evidence", ["closed", "active_attempt", "owner_mismatch", "thread_mismatch"])
def test_idle_status_requires_same_scope_closed_subagent_when_task_link_is_stale(tmp_path, monkeypatch, evidence):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _paths):
        session = "stopped-session"
        store = agent.conversation_store
        thread = store.threads.get_or_create({
            "canonical_user_id": "local-agent", "channel": "chat", "channel_user_id": "local-agent",
            "channel_conversation_id": session, "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir),
        }).thread_id
        task = agent.subagents.create_run(goal="原子代理任务", attributes={"conversation_thread_id": thread})
        store.tasks.bind({"thread_id": thread, "task_id": task.id, "goal": task.goal, "status": "active"})
        workspace = runtime_paths_for_agent(agent.config, agent.home_paths.owner_home_dir, agent.home_paths)
        locator = Path(workspace["subagent_workspace"]) / task.id / "task.json"
        task.status = "CANCELLED"
        agent.subagents.persistence.save(task)
        # 原件已发表，但关联更新仍待重做。只读状态请求不能替写者完成关联收尾。
        path = Path(json.loads(locator.read_text(encoding="utf-8"))["canonical_state_ref"])
        canonical = json.loads(path.read_text(encoding="utf-8"))
        if evidence == "active_attempt":
            canonical["runner_active_attempt_id"] = "attempt-1796001599-12345678"
        elif evidence == "owner_mismatch":
            canonical["owner"] = "another-owner"
        elif evidence == "thread_mismatch":
            canonical["attributes"]["conversation_thread_id"] = "another-thread"
        if evidence != "closed":
            write_json_file_atomic(path, canonical)
        before = path.read_bytes()
        code, result = _post(server, agent, "/control", {"command": "/status", "conversation_id": session},
                             user="local-agent", channel="chat", conversation=session)
        assert code == 200, result
        if evidence == "closed":
            assert result["ok"] and result["task_status"]["state"] == "idle", result
        else:
            assert result["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN", result
            assert result["coverage_gaps"] == ["STATUS_TASK_LINKS_UNSETTLED"]
        assert store.tasks.load(task.id).status == "active"
        assert path.read_bytes() == before
