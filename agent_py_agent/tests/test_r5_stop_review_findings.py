"""r5-stop 评审：IO 预算到期按暂态推迟、新回合接管不记部分停止、快照回合已结束时 TUI 与只带回合号的客户端同路。"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import control_service, request_worker, stop_convergence
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.tests.test_r5_stop_finished_target import (
    _REQUEST_ID,
    _ROOMY_FIRST_WAIT_SECONDS,
    _assert_confirmed,
    _finish_before_first_delivery,
    _promoted_foreground,
    _tui_stop,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import _receipt_path, _request
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway

_BUDGET_EXPIRED = "local IO resource budget expired"


def _expired_budget(*_args, **_kwargs):
    raise BlockingIOError(_BUDGET_EXPIRED)


def test_budget_expiry_after_the_deadline_is_retried_not_settled_unproven(gateway, monkeypatch):
    agent, paths, _ = gateway
    manifest = {"frozen_at": time.time() - 10 * stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS,
                "acted": {"requests": ["r-syn"], "roots": [], "turns": [], "processes": []}}
    monkeypatch.setattr(stop_convergence, "settle_marked_queued_stops", lambda *_args: None)
    monkeypatch.setattr(stop_convergence, "evaluate_stop_proofs", _expired_budget)
    # 期限后核证读到 IO 预算到期：这是暂态，按锁忙同样上抛由车道重试，不能把全部证明记为未成立。
    with pytest.raises(BlockingIOError):
        operations._settle_and_evaluate_stop(agent, paths, None, manifest)


def test_budget_expiry_while_closing_a_root_is_not_a_partial_stop(gateway, monkeypatch):
    agent, _, _ = gateway
    scope = control_service.GatewayControlScope(user_id="u-1", channel="feishu", conversation_id="c-1")
    active = control_service._GatewayRequestRecord(None, {"id": "t-syn"})
    monkeypatch.setattr(control_service, "_prepare_main_task_stop", _expired_budget)
    manifest = {"candidates": {"requests": [], "roots": ["t-syn"], "turns": [], "processes": []}}
    with stop_convergence.stop_targets_scope(manifest) as targets:
        with pytest.raises(BlockingIOError):
            control_service._stop_active_task(agent, active, scope)
    # 部分停止标记会让回执永远不能收为 completed；暂态只能推迟，不能留下这个标记。
    assert not targets.partial


def test_lane_defers_budget_expiry_without_counting_a_failure(gateway, monkeypatch):
    agent, paths, _ = gateway
    operation_id = "gwctl-msg-" + "b" * 32
    monkeypatch.setattr(operations, "_advance_stop_obligation", _expired_budget)
    errors = stop_convergence.stop_watermark()["counts"].get("drain_stop_obligation_error", 0)
    assert stop_convergence.note_stop_obligation(paths, operation_id)
    operations.drain_stop_obligations(agent, paths)
    record = stop_convergence._INDEXES[stop_convergence._root_key(paths)].records[operation_id]
    # 推迟照常，但不计连续失败：负载下的预算到期不会累积到放弃义务。
    assert record["checks"] == 1 and record["failures"] == 0
    assert stop_convergence.stop_watermark()["counts"].get("drain_stop_obligation_error", 0) == errors
    stop_convergence.settle_stop_obligation(paths, operation_id)


def test_snapshot_only_tui_stop_reaches_the_frozen_root(gateway, monkeypatch):
    _, claim, repo, run, expected, _ = _promoted_foreground(gateway)
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", _ROOMY_FIRST_WAIT_SECONDS)
    _finish_before_first_delivery(gateway, monkeypatch, claim, repo, run)
    # 只带执行快照、不带 expected_turn_id：按快照里的请求回合号认冻结的同号根。
    code, body = _request(gateway, "POST", "/client/turn-stop", {
        "message_id": "stop-snapshot-only", "scope": "thread", "expected_execution": expected.to_dict()})
    _assert_confirmed(gateway, code, body)


@pytest.mark.parametrize("client", ["tui_snapshot", "turn_id_only"])
def test_user_turn_takeover_is_refused_without_marking_the_stop_partial(gateway, monkeypatch, client):
    agent, paths, _ = gateway
    _, claim, repo, run, expected, _ = _promoted_foreground(gateway)
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", _ROOMY_FIRST_WAIT_SECONDS)
    original_finish = request_worker._finish_claimed_gateway_request
    successor = []

    def finish_then_take_over(*args, **kwargs):
        result = original_finish(*args, **kwargs)
        # 原请求被围栏中断后，新的用户回合在同一主运行上起了新一代。
        successor.append(str(repo.create_attempt(run["agent_run_id"])["attempt_id"]))
        return result

    monkeypatch.setattr(request_worker, "_finish_claimed_gateway_request", finish_then_take_over)
    _finish_before_first_delivery(gateway, monkeypatch, claim, repo, run)
    code, body = _tui_stop(gateway, expected, f"stop-takeover-{client}", client)
    assert code in {200, 202}, body
    manifest = read_json_file(_receipt_path(gateway, body["operation_id"]))["stop_manifest"]
    assert successor and not manifest.get("acted_partial"), manifest
    # 新代不被这次停止触碰：仍是当前执行代次并持有执行锁。
    current = repo.main_agent_run_for_task(_REQUEST_ID)
    assert current["current_attempt_id"] == successor[0]
    assert repo.get_attempt(successor[0])["status"] != "cancelled"
    assert repo.has_active_exec_lock(run["agent_run_id"])


@pytest.mark.parametrize("client", ["tui_snapshot", "turn_id_only"])
def test_stop_reaches_the_frozen_root_while_a_background_task_holds_the_thread(gateway, monkeypatch, client):
    agent, paths, _ = gateway
    thread, claim, repo, run, expected, _ = _promoted_foreground(gateway)
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", _ROOMY_FIRST_WAIT_SECONDS)
    store = agent.conversation_store
    original_finish = request_worker._finish_claimed_gateway_request
    background = {}

    def finish_then_background_slice(*args, **kwargs):
        result = original_finish(*args, **kwargs)
        # 原请求放下前台认领后，一个后台任务切片接过了同一线程。
        foreground = store.claims.load(thread.thread_id)
        if foreground and foreground.get("status") == "running":
            store.claims.finish({"thread_id": thread.thread_id, "claim_id": foreground["claim_id"], "status": "cancelled"})
        store.tasks.bind({"task_id": "bg-syn-task", "thread_id": thread.thread_id, "status": "active"})
        background.update(store.claims.acquire({"thread_id": thread.thread_id, "task_id": "bg-syn-task",
                                                "reason": "background_main_agent", "lease_seconds": 60}))
        return result

    monkeypatch.setattr(request_worker, "_finish_claimed_gateway_request", finish_then_background_slice)
    _finish_before_first_delivery(gateway, monkeypatch, claim, repo, run)
    code, body = _tui_stop(gateway, expected, f"stop-bg-thread-{client}", client)
    assert background.get("claim_id"), background
    _assert_confirmed(gateway, code, body)
    # 后台任务不在冻结清单里：链接与认领都不被这次停止触碰。
    assert store.tasks.load("bg-syn-task").status == "active"
    assert store.claims.load(thread.thread_id)["claim_id"] == background["claim_id"]
