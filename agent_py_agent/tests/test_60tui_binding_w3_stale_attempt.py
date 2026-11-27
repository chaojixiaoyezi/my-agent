"""60-TUI 2026-11-27 审计 9a 回归：丢了执行权的旧持有者留下的未绑定 attempt 不能把整个请求判成持久化失败。

w39 被认领 47 次后以 CONVERSATION_PERSISTENCE_UNAVAILABLE / execution_binding_changed 结束，回执没说哪个 ID 变了。
核心先 create_attempt 再发布 bind_runtime_authority；发布被请求栅栏拒绝或中断即终止、尚未进入模型或工具，
所以"同一 agent_run 上比请求绑定更新、且没有任何工具操作"的 current attempt 是无副作用的未绑定 attempt。
"""

from __future__ import annotations

import json
import time
import uuid
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_binding, request_execution
from agent_py_agent.agent.gateway_parts.request_errors import ConversationPersistenceError
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


def _repo(tmp_path) -> RuntimeRepository:
    return RuntimeRepository(str(tmp_path / f"runtime-{uuid.uuid4().hex[:8]}.db"))


def _seed(repo: RuntimeRepository, request_id: str, *, bound_status: str = "cancelled",
          stale_status: str = "failed", stale_tool: bool = False, bound_tool: bool = False):
    """请求绑定 A1（gen 1）；之后旧持有者建了 A2（gen 2）却没能发布绑定。"""
    record = repo.record_run_creation(owner_id="local/main", goal="w39", conversation_task_id=request_id,
                                      run_id=request_id, role="main")
    agent_run_id, bound = record["agent_run_id"], record["attempt_id"]
    if bound_tool:
        operation = repo.create_tool_operation(agent_run_id=agent_run_id, attempt_id=bound, operation_type="write_file")
        repo.mark_operation_executing(operation["operation_id"])
        repo.settle_operation(operation["operation_id"], "SUCCEEDED", {"ok": True})
    stale = str(repo.create_attempt(agent_run_id)["attempt_id"])
    if stale_tool:
        repo.create_tool_operation(agent_run_id=agent_run_id, attempt_id=stale, operation_type="write_file")
    now = time.time()
    with repo.transaction() as conn:
        conn.execute("UPDATE agent_attempts SET status=?, ended_at=? WHERE attempt_id=?", (bound_status, now, bound))
        conn.execute("UPDATE agent_attempts SET status=?, ended_at=? WHERE attempt_id=?", (stale_status, now, stale))
        conn.execute("UPDATE agent_runs SET status=?, updated_at=? WHERE agent_run_id=?",
                     ("failed" if stale_status == "failed" else stale_status, now, agent_run_id))
    return agent_run_id, bound, stale


def _recover(repo, request_id, agent_run_id, bound, recorded=None):
    return repo.recover_recorded_active_turn_attempt(
        task_id=request_id, run_id=request_id, recorded_operation_facts=recorded or {}, operator="w3-test",
        expected_attempt_id=bound, expected_agent_run_id=agent_run_id,
    )


def test_stale_unbound_attempt_is_not_a_binding_change(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, stale = _seed(repo, "gw-w39-stale")
    result = _recover(repo, "gw-w39-stale", agent_run_id, bound)
    assert result["status"] == "not_required"
    assert result["reason"] == "attempt_already_terminal"
    assert result["attempt_id"] == stale
    assert result["binding_mismatch"] == {"attempt_id": {"expected": bound, "actual": stale}}
    facts = result["stale_unbound_attempt"]
    assert (facts["attempt_generation"], facts["bound_attempt_generation"]) == (2, 1)
    assert facts["bound_attempt_status"] == "cancelled"


def test_newer_attempt_with_tool_operation_still_blocks_with_exact_ids(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, stale = _seed(repo, "gw-w39-ran-tools", stale_tool=True)
    result = _recover(repo, "gw-w39-ran-tools", agent_run_id, bound)
    assert result["status"] == "blocked"
    assert result["reason"] == "execution_binding_changed"
    assert result["binding_mismatch"] == {"attempt_id": {"expected": bound, "actual": stale}}
    assert "stale_unbound_attempt" not in result


def test_agent_run_change_reports_expected_and_actual(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, stale = _seed(repo, "gw-w39-run-changed")
    result = _recover(repo, "gw-w39-run-changed", "agentrun-other", stale)
    assert result["reason"] == "execution_binding_changed"
    assert result["binding_mismatch"] == {"agent_run_id": {"expected": "agentrun-other", "actual": agent_run_id}}


def test_older_current_attempt_is_not_treated_as_stale(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, stale = _seed(repo, "gw-w39-older")
    result = _recover(repo, "gw-w39-older", agent_run_id, "attempt-never-existed")
    assert result["reason"] == "execution_binding_changed"
    assert result["binding_mismatch"]["attempt_id"] == {"expected": "attempt-never-existed", "actual": stale}


def test_unknown_bound_attempt_still_needs_effect_proof(tmp_path):
    # 请求绑定的 attempt 是 unknown 且执行过工具：缺耐久记录时按副作用证明拒绝，而不是笼统的绑定变化。
    repo = _repo(tmp_path)
    agent_run_id, bound, _stale = _seed(repo, "gw-w39-unknown", bound_status="unknown", bound_tool=True)
    result = _recover(repo, "gw-w39-unknown", agent_run_id, bound)
    assert result["status"] == "blocked"
    assert result["reason"] != "execution_binding_changed"
    assert result["attempt_id"] == bound
    assert "binding_mismatch" in result and "stale_unbound_attempt" in result


def test_gateway_error_names_execution_attempts_and_lease_epoch(monkeypatch):
    blocked = {"recovered": False, "status": "blocked", "reason": "execution_binding_changed",
               "binding_mismatch": {"attempt_id": {"expected": "a1", "actual": "a2"}}}
    repo = SimpleNamespace(recover_recorded_active_turn_attempt=lambda **kwargs: blocked)
    context = SimpleNamespace(
        request={"execution_attempt_id": "gateway-attempt-new", "lease_epoch": 47}, request_id="gwreq",
        agent=SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo)),
    )
    monkeypatch.setattr(request_binding, "gateway_request_is_active_turn_recovery", lambda *args: True)
    monkeypatch.setattr(request_binding, "gateway_runtime_authority", lambda *args: {
        "task_id": "task", "run_id": "gwreq", "attempt_id": "a1", "agent_run_id": "ar",
        "gateway_execution_attempt_id": "gateway-attempt-old",
    })
    with pytest.raises(ConversationPersistenceError) as caught:
        request_execution._recover_gateway_active_turn_authority(context, [])
    detail = json.loads(str(caught.value).split("：", 1)[1])
    assert detail["binding_mismatch"] == {"attempt_id": {"expected": "a1", "actual": "a2"}}
    assert detail["gateway_binding"] == {"bound_execution_attempt_id": "gateway-attempt-old",
                                         "current_execution_attempt_id": "gateway-attempt-new", "lease_epoch": 47}
