"""三方审计 H12 / GPT-6 Pro P1-01 回归：新代零操作的 attempt 不能掩盖请求实际绑定 attempt 的未核实副作用。

Gateway 绑定停在 A1；A2（同一 agent_run、更新代次、零工具操作）取代 A1 后没能发布绑定。旧实现只在 A1 标签是 unknown
时核对 A1 的工具终态、耐久回执和资源 mutation；A1 被取代转成 cancelled（正常路径）或 failed 时跳过证明，恢复返回
recovered/not_required，Gateway 接受后可能重复真实副作用。现在不看生命周期标签，A1 一律在同一恢复事务里过原证明。
主序列只经公开仓储 API（record_run_creation / create_tool_operation / create_attempt / settle_agent_run），不直接改 SQL。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import request_binding, request_execution
from agent_py_agent.agent.gateway_parts.request_errors import (
    ActiveTurnOutcomeUncertainError,
    ConversationPersistenceError,
)
from agent_py_agent.tests.test_60tui_binding_w3_stale_attempt import _recover, _repo, _seed

_SCOPE = "workspace:/h12-report"


# LLM: 公开 API 复现 GPT 的序列：A1 领取并启动（可选结算）一个工具、可选声明资源修改；A2 取代 A1（A1 原子转 cancelled，
#   未结算操作保留为 UNKNOWN、未确认 mutation 标 DIRTY）；A2 发布绑定前失败（settle_agent_run 收口为 failed）。
# 函数用途: 建出“请求绑定 A1、current 是零操作 A2”的运行账，返回 (agent_run_id, A1, A2, A1 的操作 ID 或空串)。
def _superseded_chain(repo, request_id, *, op_status="", mutation=False):
    record = repo.record_run_creation(owner_id="local/main", goal="h12", conversation_task_id=request_id,
                                      run_id=request_id, role="main")
    agent_run_id, bound = str(record["agent_run_id"]), str(record["attempt_id"])
    operation_id = ""
    if op_status:
        operation_id = str(repo.create_tool_operation(agent_run_id=agent_run_id, attempt_id=bound,
                                                      operation_type="write_file")["operation_id"])
        repo.mark_operation_executing(operation_id)
        if op_status != "EXECUTING":
            repo.settle_operation(operation_id, op_status, {"ok": True})
    if mutation:
        repo.begin_mutation(canonical_scope=_SCOPE, attempt_id=bound)
    stale = str(repo.create_attempt(agent_run_id)["attempt_id"])
    assert repo.settle_agent_run(agent_run_id=agent_run_id, status="failed", attempt_id=stale)["settled"] is True
    assert str(repo.get_attempt(bound)["status"]) == "cancelled"
    return agent_run_id, bound, stale, operation_id


# 函数用途: 读出某 attempt 的工具操作状态，证明恢复核对只读、不重放也不改写旧代的操作。
def _statuses(repo, attempt_id):
    return [(str(row["operation_id"]), str(row["status"])) for row in repo.operations_for_attempt(attempt_id)]


def _archived(operation_id, status="SUCCEEDED", operation_type="write_file"):
    return {operation_id: {"status": status, "operation_type": operation_type}}


def test_cancelled_bound_attempt_with_unsettled_operation_blocks(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, stale, operation_id = _superseded_chain(repo, "gw-h12-unsettled", op_status="EXECUTING")
    before = _statuses(repo, bound)
    assert before == [(operation_id, "UNKNOWN")]  # 取代保留了“可能已执行”的事实
    result = _recover(repo, "gw-h12-unsettled", agent_run_id, bound)
    assert result["status"] == "blocked" and result["recovered"] is False
    assert result["reason"] == "operation_outcome_uncertain"
    assert result["attempt_id"] == bound and result["blocking_operation_ids"] == [operation_id]
    assert result["binding_mismatch"] == {"attempt_id": {"expected": bound, "actual": stale}}
    assert result["stale_unbound_attempt"]["bound_attempt_status"] == "cancelled"
    assert _statuses(repo, bound) == before and _statuses(repo, stale) == []


def test_cancelled_bound_attempt_with_executed_success_and_no_archive_blocks(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, _stale, operation_id = _superseded_chain(repo, "gw-h12-no-archive", op_status="SUCCEEDED")
    result = _recover(repo, "gw-h12-no-archive", agent_run_id, bound)
    assert result["status"] == "blocked" and result["reason"] == "operation_record_incomplete"
    assert result["attempt_id"] == bound
    assert result["missing_operation_ids"] == [operation_id] and result["mismatched_operation_ids"] == []
    assert _statuses(repo, bound) == [(operation_id, "SUCCEEDED")]


def test_cancelled_bound_attempt_with_mismatched_archive_blocks(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, _stale, operation_id = _superseded_chain(repo, "gw-h12-mismatch", op_status="SUCCEEDED")
    result = _recover(repo, "gw-h12-mismatch", agent_run_id, bound, _archived(operation_id, status="FAILED"))
    assert result["status"] == "blocked" and result["reason"] == "operation_record_incomplete"
    assert result["mismatched_operation_ids"] == [operation_id] and result["missing_operation_ids"] == []


def test_cancelled_bound_attempt_with_matching_archive_is_not_required(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, stale, operation_id = _superseded_chain(repo, "gw-h12-proven", op_status="SUCCEEDED")
    result = _recover(repo, "gw-h12-proven", agent_run_id, bound, _archived(operation_id))
    assert result["status"] == "not_required" and result["reason"] == "attempt_already_terminal"
    assert result["attempt_id"] == stale
    assert _statuses(repo, bound) == [(operation_id, "SUCCEEDED")]


@pytest.mark.parametrize("bound_status", ["cancelled", "failed", "unknown"])
def test_bound_attempt_label_never_skips_effect_proof(tmp_path, bound_status):
    # 同一成功工具、空归档，只换 A1 的生命周期标签（沿用 w3 夹具的标签写法）：三种标签都必须按回执缺失阻断。
    repo = _repo(tmp_path)
    request_id = f"gw-h12-label-{bound_status}"
    agent_run_id, bound, _stale = _seed(repo, request_id, bound_status=bound_status, bound_tool=True)
    [(operation_id, status)] = _statuses(repo, bound)
    assert status == "SUCCEEDED"
    blocked = _recover(repo, request_id, agent_run_id, bound)
    assert blocked["status"] == "blocked" and blocked["reason"] == "operation_record_incomplete"
    assert blocked["attempt_id"] == bound and blocked["missing_operation_ids"] == [operation_id]
    assert blocked["stale_unbound_attempt"]["bound_attempt_status"] == bound_status
    proven = _recover(repo, request_id, agent_run_id, bound, _archived(operation_id))
    assert proven["status"] == "not_required" and proven["reason"] == "attempt_already_terminal"


@pytest.mark.parametrize("state", ["DIRTY", "MUTATING"])
def test_bound_attempt_with_unstable_resource_blocks(tmp_path, state):
    repo = _repo(tmp_path)
    request_id = f"gw-h12-resource-{state.lower()}"
    agent_run_id, bound, _stale, operation_id = _superseded_chain(
        repo, request_id, op_status="SUCCEEDED", mutation=state == "DIRTY")
    if state == "MUTATING":
        repo.begin_mutation(canonical_scope=_SCOPE, attempt_id=bound)  # 取代之后仍挂在 A1 名下的未完成修改
    mutation = repo.mutation_for_scope(_SCOPE)
    assert str(mutation["state"]) == state and str(mutation["attempt_id"]) == bound
    result = _recover(repo, request_id, agent_run_id, bound, _archived(operation_id))
    assert result["status"] == "blocked" and result["reason"] == "resource_state_uncertain"
    assert result["blocking_mutation_ids"] == [str(mutation["mutation_id"])]
    assert str(repo.mutation_for_scope(_SCOPE)["state"]) == state  # 证明只读，不洗白资源


def test_zero_operation_bound_attempt_is_still_recoverable(tmp_path):
    repo = _repo(tmp_path)
    agent_run_id, bound, stale, _operation_id = _superseded_chain(repo, "gw-h12-empty")
    result = _recover(repo, "gw-h12-empty", agent_run_id, bound)
    assert result["status"] == "not_required" and result["attempt_id"] == stale
    assert result["stale_unbound_attempt"]["bound_attempt_status"] == "cancelled"


def test_newer_generation_operation_still_rejects(tmp_path):
    repo = _repo(tmp_path)
    record = repo.record_run_creation(owner_id="local/main", goal="h12", conversation_task_id="gw-h12-newer",
                                      run_id="gw-h12-newer", role="main")
    agent_run_id, bound = str(record["agent_run_id"]), str(record["attempt_id"])
    stale = str(repo.create_attempt(agent_run_id)["attempt_id"])
    repo.create_tool_operation(agent_run_id=agent_run_id, attempt_id=stale, operation_type="write_file")
    result = _recover(repo, "gw-h12-newer", agent_run_id, bound)
    assert result["status"] == "blocked" and result["reason"] == "execution_binding_changed"
    assert "stale_unbound_attempt" not in result


# 函数用途: 用真实仓储驱动 Gateway 的活动回合恢复桥，身份取自请求绑定的 A1。
def _gateway_recover(monkeypatch, repo, request_id, agent_run_id, bound, archive):
    context = SimpleNamespace(request={}, request_id=request_id,
                              agent=SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo)))
    monkeypatch.setattr(request_binding, "gateway_request_is_active_turn_recovery", lambda *args: True)
    monkeypatch.setattr(request_binding, "gateway_runtime_authority", lambda *args: {
        "task_id": request_id, "run_id": request_id, "attempt_id": bound, "agent_run_id": agent_run_id,
    })
    return request_execution._recover_gateway_active_turn_authority(context, archive)


def test_gateway_bridge_rejects_unresolved_bound_effect(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    agent_run_id, bound, _stale, operation_id = _superseded_chain(repo, "gw-h12-bridge", op_status="EXECUTING")
    with pytest.raises(ActiveTurnOutcomeUncertainError) as caught:
        _gateway_recover(monkeypatch, repo, "gw-h12-bridge", agent_run_id, bound, [])
    assert operation_id in str(caught.value) and bound in str(caught.value)
    assert _statuses(repo, bound) == [(operation_id, "UNKNOWN")]


def test_gateway_bridge_rejects_missing_receipt_and_accepts_proven_archive(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    agent_run_id, bound, _stale, operation_id = _superseded_chain(repo, "gw-h12-bridge-ok", op_status="SUCCEEDED")
    with pytest.raises(ConversationPersistenceError) as caught:
        _gateway_recover(monkeypatch, repo, "gw-h12-bridge-ok", agent_run_id, bound, [])
    assert not isinstance(caught.value, ActiveTurnOutcomeUncertainError)
    assert "operation_record_incomplete" in str(caught.value)
    archive = [{"operation_id": operation_id, "tool_operation_status": "SUCCEEDED", "tool": "write_file"}]
    assert _gateway_recover(monkeypatch, repo, "gw-h12-bridge-ok", agent_run_id, bound, archive) is None
