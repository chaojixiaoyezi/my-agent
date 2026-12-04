"""Perf3 #1：已结束子代的链接常驻活动集时，会话状态按已核实的同 owner 规范终态收敛，身份不符仍保持未知。"""

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post


def _status(server, agent, session):
    return _post(server, agent, "/control", {"command": "/status", "conversation_id": session},
                 user="local-agent", channel="chat", conversation=session)


def _bound_subagent(agent, session, *, status):
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "local-agent", "channel": "chat", "channel_user_id": "local-agent",
        "channel_conversation_id": session, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    }).thread_id
    task = agent.subagents.create_run(goal="已结束子代理", attributes={"conversation_thread_id": thread})
    store.tasks.bind({"thread_id": thread, "task_id": task.id, "goal": task.goal, "status": "active"})
    task.status = status
    agent.subagents.persistence.save(task)
    return store, thread, task


def _canonical_path(agent, task_id) -> Path:
    workspace = runtime_paths_for_agent(agent.config, agent.home_paths.owner_home_dir, agent.home_paths)
    locator = Path(workspace["subagent_workspace"]) / task_id / "task.json"
    return Path(json.loads(locator.read_text(encoding="utf-8"))["canonical_state_ref"])


# BLOCKED 走真实投影：runner 收尾把链接 CAS 成 BLOCKED，它按设计不属于非活动链接，永久留在活动集。
# 其余三种是规范终态已发表、链接投影迟到或丢失的窗口。
@pytest.mark.parametrize(("status", "link_status"), [
    ("BLOCKED", "BLOCKED"),
    ("FAILED", "active"),
    ("TIMEOUT", "active"),
    ("CHANNEL_ERROR", "active"),
])
def test_ended_subagent_link_in_active_set_settles_status_to_idle(tmp_path, monkeypatch, status, link_status):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _paths):
        session = f"ended-{status.lower()}"
        store, thread, task = _bound_subagent(agent, session, status=status)
        if link_status != "active":
            assert store.tasks.update_status(
                {"task_id": task.id, "status": link_status, "expected_status": "active"}) is not None
        assert task.id in store.threads.require(thread).active_task_ids
        canonical = _canonical_path(agent, task.id)
        before = canonical.read_bytes()
        # 结束态不随查询次数变化；第二次读取证明不是一次性窗口。
        for _ in range(2):
            code, result = _status(server, agent, session)
            assert code == 200, result
            assert result["ok"] is True, result
            assert result["task_status"]["state"] == "idle", result
            # 已核验没有活跃子代时投影为零，字段缺失代表未核验。
            assert result["task_status"]["subagent_running"] == 0, result
        # 只读状态请求不能替写者改链接或规范状态。
        assert store.tasks.load(task.id).status == link_status
        assert task.id in store.threads.require(thread).active_task_ids
        assert canonical.read_bytes() == before


@pytest.mark.parametrize("evidence", ["active_attempt", "owner_mismatch", "owner_empty", "thread_mismatch"])
def test_blocked_link_without_same_scope_idle_evidence_stays_unknown(tmp_path, monkeypatch, evidence):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _paths):
        session = f"blocked-{evidence}"
        store, _thread, task = _bound_subagent(agent, session, status="BLOCKED")
        assert store.tasks.update_status(
            {"task_id": task.id, "status": "BLOCKED", "expected_status": "active"}) is not None
        path = _canonical_path(agent, task.id)
        canonical = json.loads(path.read_text(encoding="utf-8"))
        if evidence == "active_attempt":
            canonical["runner_active_attempt_id"] = "attempt-1796001599-12345678"
        elif evidence == "owner_mismatch":
            canonical["owner"] = "another-owner"
        elif evidence == "owner_empty":
            # 读口放行空 owner；只有结束态谓词自身的同 owner 守卫能拒绝它。
            canonical["owner"] = ""
        else:
            canonical["attributes"]["conversation_thread_id"] = "another-thread"
        write_json_file_atomic(path, canonical)
        code, result = _status(server, agent, session)
        assert code == 200, result
        assert result["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN", result
        assert result["coverage_gaps"] == ["STATUS_TASK_LINKS_UNSETTLED"]
