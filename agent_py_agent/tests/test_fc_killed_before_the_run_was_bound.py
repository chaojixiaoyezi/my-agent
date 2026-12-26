"""进程死在“这一轮的执行编号刚建好、还没写回请求”之间：模型和工具都没开始，重启后照常回答。

以前重启后对不上编号，直接告诉用户“暂时核对不上原会话或操作记录，已暂停”，这条消息得重发。编号有歧义、或已经有没结清的工具操作，仍然拒绝。
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.conversation import store_claims
from agent_py_agent.agent.gateway_parts import daemon_metadata, read_json_file, request_worker
from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery import recover_gateway_processing_requests
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _ask, _owner_agent, _Wire, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive
from agent_py_agent.tests.test_runtime_db_recover_stale import _make_repo, _seed_unknown_active_turn


def _dead_run(repo, rid, task_id, owner_id="local/main"):
    """被杀的进程留下的样子：一条根执行，执行者已死，请求里没有任何执行绑定。"""
    record = repo.record_run_creation(owner_id=owner_id, conversation_task_id=task_id, run_id=rid, role="main", goal="刚建好")
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_attempts SET status='unknown', ended_at=2 WHERE attempt_id=?", (record["attempt_id"],))
        conn.execute("UPDATE agent_runs SET status='unknown' WHERE agent_run_id=?", (record["agent_run_id"],))
    return record


@pytest.mark.parametrize("owner", ("tui", "feishu"))
def test_the_question_is_answered_after_the_restart(tmp_path, monkeypatch, owner):
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    rid, pending, _ = _ask(paths, agent, owner, "整理今天的记录")
    claim = claim_request(paths, pending)
    asked = read_json_file(claim.path)
    assert not asked.get("runtime_authority") and not asked.get("conversation_runtime")
    person = request_worker._resolve_request_agent(agent, asked)
    dead = _dead_run(person.subagents.runtime_db, rid, rid, person.home_paths.owner_id)

    monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    successor = _owner_agent(tmp_path, owner)
    assert recover_gateway_processing_requests(
        paths, startup=True, max_attempts=2, timeout_seconds=900, agent=successor, planned_restart=False)["requeued"] == 1
    update_json_file_atomic(pending, lambda row: {**row, "not_before_at": 0})  # 强杀后错开的 10 秒不在这里等
    wire = _Wire(None)
    monkeypatch.setattr(http, "post_json", wire)
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(successor, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
    terminal = read_json_file(paths.terminal / claim.path.name)
    assert terminal["terminal_response"]["ok"] is True, json.dumps(terminal["terminal_response"], ensure_ascii=False)
    assert wire.main_calls == 1
    repo = request_worker._resolve_request_agent(successor, asked).subagents.runtime_db
    assert repo.get_attempt(dead["attempt_id"])["status"] == "recovered"


def _recover(repo, rid):
    return repo.recover_recorded_active_turn_attempt(task_id="", run_id=rid, recorded_operation_facts={}, operator="test")


def test_the_run_is_found_only_when_it_is_the_only_one(tmp_path):
    repo = _make_repo(tmp_path)
    assert _recover(repo, "gwreq-1") == {"recovered": False, "status": "absent", "reason": "no_exact_run"}
    _dead_run(repo, "gwreq-1", "task-a")
    _dead_run(repo, "gwreq-1", "task-b")
    assert _recover(repo, "gwreq-1") == {"recovered": False, "status": "blocked", "reason": "identity_missing"}


def test_an_operation_without_a_record_still_blocks(tmp_path):
    repo = _make_repo(tmp_path)
    record, operation = _seed_unknown_active_turn(repo, "gwreq-1", operation_status="EXECUTING")
    result = _recover(repo, "gwreq-1")
    assert (result["status"], result["reason"], result["recovered"]) == ("blocked", "operation_outcome_uncertain", False)
    assert repo.get_attempt(record["attempt_id"])["status"] == "unknown" and repo.get_operation(operation)["status"] == "EXECUTING"
