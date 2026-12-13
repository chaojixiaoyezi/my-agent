"""r5：原前台请求已在首送前结束时，/stop 仍凭已提交的终态与原代次立即确认；负载下只答待定或已确认。"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import request_worker, stop_convergence
from agent_py_agent.agent.gateway_parts.execution_target import read_gateway_execution_target
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.subagents.models import TaskStatus
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _obligations,
    _queued,
    _receipt_path,
    _request,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway

_REQUEST_ID = "gwreq-msg-r5-finished-target"
# 首个 POST 的等待放宽，使高负载宿主上首送仍在同一 POST 内完成；四证一到齐即返回，不空等。
_ROOMY_FIRST_WAIT_SECONDS = 8.0


def _promoted_foreground(gateway, children=0):
    """同号晋升的前台请求：活动任务链接、RuntimeDB 主运行、前台租约与客户端执行快照，另可带未成请求的子代理链接。"""
    agent, paths, _ = gateway
    thread = _thread(gateway)
    store = agent.conversation_store
    claim = claim_request(paths, _queued(gateway, thread, _REQUEST_ID))
    assert claim is not None and claim.request_id == _REQUEST_ID
    store.tasks.bind({"task_id": _REQUEST_ID, "thread_id": thread.thread_id, "status": "active"})
    lease = store.claims.acquire({"thread_id": thread.thread_id, "task_id": f"gateway:{_REQUEST_ID}",
                                  "reason": "gateway_foreground_turn", "lease_seconds": 60})
    write_json_file_atomic(claim.path, {
        **read_json_file(claim.path), "turn_phase": "open", "conversation_task_id": _REQUEST_ID,
        "conversation_claim": {"schema_version": "gateway_conversation_claim.v1", "request_id": _REQUEST_ID,
                               "thread_id": thread.thread_id, "task_id": f"gateway:{_REQUEST_ID}",
                               "claim_id": lease["claim_id"]},
    })
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=_REQUEST_ID,
                                   run_id="main", thread_id=thread.thread_id, role="main")
    assert GatewayTaskBindingWriter(claim.path, _REQUEST_ID, execution_attempt_id=claim.execution_attempt_id
                                    ).bind_runtime_authority({
        "invocation_run_id": _REQUEST_ID, "task_id": _REQUEST_ID, "run_id": "main",
        "agent_run_id": run["agent_run_id"], "attempt_id": run["attempt_id"]})
    child_ids = []
    for _ in range(children):
        child = agent.subagents.create_run(goal="合成子任务", parent_id=_REQUEST_ID, root_id=_REQUEST_ID,
                                           depth=1, role="worker")
        child.status = TaskStatus.DONE.value
        agent.subagents.save(child)
        row = repo.agent_run_for_run_id(child.id)
        if row is not None and row["current_attempt_id"]:
            repo.settle_agent_run(agent_run_id=row["agent_run_id"], status="done", attempt_id=row["current_attempt_id"],
                                  payload={"status": "done", "runtime_status": "done"})
        # 已结束的子代理自己的会话链接留在同一线程里仍为 active，但它从未成为网关请求。
        store.tasks.bind({"task_id": child.id, "thread_id": thread.thread_id, "status": "active"})
        child_ids.append(child.id)
    expected = read_gateway_execution_target(paths, store, thread.thread_id)
    assert expected is not None and expected.kind == "request" and expected.turn_id == _REQUEST_ID
    return thread, claim, repo, run, expected, child_ids


def _finish_before_first_delivery(gateway, monkeypatch, claim, repo, run):
    """围栏发表后、首送前原请求自行结束（被围栏中断）：终态已提交、原代次已取消，同号根链接仍为 active。"""
    agent, paths, _ = gateway
    original = operations.execute_gateway_conversation_control
    finished = []

    def finish_then_deliver(*args, **kwargs):
        if not finished:
            assert read_json_file(claim.path)["tool_stop_fence"]
            assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="cancelled",
                                         attempt_id=run["attempt_id"],
                                         payload={"status": "cancelled", "runtime_status": "cancelled"}
                                         ).get("settled") is True
            request_worker._finish_claimed_gateway_request(
                paths, claim.path, _REQUEST_ID,
                {"id": _REQUEST_ID, "status": "interrupted", "ok": False, "response": "已中断"},
                conversation_store=agent.conversation_store, execution_agent=agent,
                expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
            )
            assert (paths.terminal / f"{_REQUEST_ID}.json").is_file() and not claim.path.exists()
            assert agent.conversation_store.tasks.load(_REQUEST_ID).status == "active"
            finished.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(operations, "execute_gateway_conversation_control", finish_then_deliver)
    return finished


def _tui_stop(gateway, expected, message_id, client="tui_snapshot"):
    body = {"message_id": message_id, "scope": "thread", "expected_turn_id": expected.turn_id}
    if client == "tui_snapshot":
        body["expected_execution"] = expected.to_dict()
    # turn_id_only：飞书等只带回合号、不带执行快照的客户端，须与 TUI 走同一停止路径。
    return _request(gateway, "POST", "/client/turn-stop", body)


def _drain(gateway):
    agent, paths, _ = gateway
    deadline = time.monotonic() + 10
    while _obligations(gateway) and time.monotonic() < deadline:
        delay = operations.drain_stop_obligations(agent, paths)
        time.sleep(min(delay or 0.05, 0.2))


def _assert_confirmed(gateway, code, body):
    assert code in {200, 202} and body["control_state"] in {"completed", "stop_convergence_pending"}, body
    first = read_json_file(_receipt_path(gateway, body["operation_id"]))["stop_manifest"]
    # 首个 POST 内已把停止送达冻结的同号根，不再欠首送；之后只剩本进程资源清理线程的结束确认。
    assert first["acted"]["roots"] == [_REQUEST_ID] and not first.get("pending_first_delivery"), first
    _drain(gateway)
    stored = read_json_file(_receipt_path(gateway, body["operation_id"]))
    convergence = stored["result"]["details"]["convergence"]
    assert stored["state"] == "completed" and convergence["proofs"] == _ALL_PROVEN, convergence
    assert convergence["pending"] == []
    code, status = _request(gateway, "GET", f"/control-status/{body['operation_id']}")
    assert code == 200 and status["control_state"] == "completed" and status["delivery_status"] == "accepted", status
    manifest = stored["stop_manifest"]
    assert manifest["acted"]["requests"] == [_REQUEST_ID] and manifest["acted"]["roots"] == [_REQUEST_ID]
    assert not manifest.get("pending_first_delivery") and not manifest.get("acted_partial")
    assert _obligations(gateway) == []
    return stored


@pytest.mark.parametrize("client", ["tui_snapshot", "turn_id_only"])
def test_stop_on_request_finished_before_first_delivery_confirms_with_all_four_proofs(gateway, monkeypatch, client):
    agent, paths, _ = gateway
    _, claim, repo, run, expected, _ = _promoted_foreground(gateway)
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", _ROOMY_FIRST_WAIT_SECONDS)
    finished = _finish_before_first_delivery(gateway, monkeypatch, claim, repo, run)
    code, body = _tui_stop(gateway, expected, "stop-finished-target", client)
    assert finished == [True]
    stored = _assert_confirmed(gateway, code, body)
    assert stored["stop_manifest"]["stop_roots"] == [_REQUEST_ID]
    # 证据是已提交的事实：原代次已取消且不持执行锁，根链接由本次停止关闭，不再能被唤醒续跑。
    assert repo.get_attempt(run["attempt_id"])["status"] == "cancelled"
    assert not repo.has_active_exec_lock(run["agent_run_id"])
    assert agent.conversation_store.tasks.load(_REQUEST_ID).status == "interrupted"
    # 同 ID 重试只回放已确认的原回执。
    code, again = _tui_stop(gateway, expected, "stop-finished-target", client)
    assert code == 200 and again["operation_id"] == body["operation_id"] and again["control_state"] == "completed"


def test_subagent_roots_that_never_became_requests_do_not_hold_the_stop_open(gateway, monkeypatch):
    agent, paths, _ = gateway
    _, claim, repo, run, expected, children = _promoted_foreground(gateway, children=2)
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", _ROOMY_FIRST_WAIT_SECONDS)
    _finish_before_first_delivery(gateway, monkeypatch, claim, repo, run)
    code, body = _tui_stop(gateway, expected, "stop-finished-with-children")
    stored = _assert_confirmed(gateway, code, body)
    manifest = stored["stop_manifest"]
    # 子代理链接只进入首次受理的候选，从未成为网关请求，也不是本次停止的投递目标。
    assert set(children) <= set(manifest["candidates"]["roots"]) and manifest["candidates"]["requests"] == [_REQUEST_ID]
    assert not any((paths.processing / f"{child}.json").exists() or (paths.terminal / f"{child}.json").exists()
                   for child in children)
    assert manifest["stop_roots"] == [_REQUEST_ID]
    assert not set(children) & {item["id"] for item in stored["result"]["details"]["convergence"]["pending"]}


@pytest.mark.parametrize("busy", ["freeze_outlasts_http_budget", "io_budget_during_proofs"])
def test_stop_under_busy_io_answers_pending_or_confirmed_never_500_or_503(gateway, monkeypatch, busy):
    agent, paths, _ = gateway
    _, claim, repo, run, expected, _ = _promoted_foreground(gateway)
    if busy == "freeze_outlasts_http_budget":
        monkeypatch.setattr(operations, "_STOP_RESPONSE_MARGIN_SECONDS", 0.05)
        original_freeze = stop_convergence.freeze_stop_manifest

        def slow_freeze(*args, **kwargs):
            manifest = original_freeze(*args, **kwargs)
            time.sleep(0.5)  # 负载下冻结耗尽首个 POST 的 0.25 秒锁期限
            return manifest

        monkeypatch.setattr(stop_convergence, "freeze_stop_manifest", slow_freeze)
    else:
        monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", _ROOMY_FIRST_WAIT_SECONDS)
        original_evaluate = stop_convergence.evaluate_stop_proofs
        calls = []

        def busy_once(*args, **kwargs):
            if not calls:
                calls.append(True)
                raise BlockingIOError("local IO resource budget expired")
            return original_evaluate(*args, **kwargs)

        monkeypatch.setattr(stop_convergence, "evaluate_stop_proofs", busy_once)
    _finish_before_first_delivery(gateway, monkeypatch, claim, repo, run)
    code, body = _tui_stop(gateway, expected, f"stop-busy-{busy}")
    assert code in {200, 202}, body
    assert body["control_state"] in {"prepared", "executing", "stop_convergence_pending", "completed"}, body
    operation_id = body["operation_id"]
    assert _receipt_path(gateway, operation_id).is_file()
    # 待定回执由原停止车道按磁盘上的冻结清单推进，用户无需重发。
    _drain(gateway)
    stored = read_json_file(_receipt_path(gateway, operation_id))
    assert stored["state"] == "completed", stored["result"]
    assert stored["result"]["details"]["convergence"]["proofs"] == _ALL_PROVEN
    code, status = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and status["control_state"] == "completed"
