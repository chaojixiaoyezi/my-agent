"""S1 复核（Neon P1-2/P2-6）：停止回执收为终态后投递状态不再停在 unknown，IM 观察者不会永久轮询。"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from dataclasses import replace

import pytest

from agent_py_agent.agent.adapter.delivery import (
    GatewayControlReceiptResult,
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    GatewayReplyReceiptCallbacks,
    PendingGatewayReply,
)
from agent_py_agent.agent.gateway_parts import background_resource_report, stop_convergence
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts.background_resource_report import SessionLeftoverStop
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.subagents import cancellation
from agent_py_agent.tests.test_control_receipt_delivery_closure import delivery_case
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _obligations,
    _receipt_path,
    _request,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def _control_stop(gateway, message_id):
    return _request(gateway, "POST", "/control", {"command": "/stop", "metadata": {"message_id": message_id}})


def _active_task_with_child(gateway):
    """本会话一个仍 active 的根任务（主执行轮已登记）带一个子代理；不起真实模型或进程。"""
    agent = gateway[0]
    thread = _thread(gateway)
    agent.conversation_store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task", "goal": "停止测试",
                                         "status": "active"})
    agent.subagents.runtime_db.record_run_creation(
        owner_id=agent.home_paths.owner_id, conversation_task_id="task", run_id="main",
        thread_id=thread.thread_id, role="main",
    )
    child = agent.subagents.create_run(
        goal="子代理停止验证", thought="测试", plan=["读取资料"], parent_id="main", root_id="main",
        attributes={"conversation_task_id": "task", "conversation_thread_id": thread.thread_id},
    )
    return agent.subagents.lifecycle.prepare_runner_attempt(child.id)


def _refuse_until(monkeypatch, run_id, gate):
    """子代理执行权关闭在 gate 打开前一直遇到“本次未执行”的可重试准入拒绝。"""
    original = cancellation._close_authority

    def close(*args, **kwargs):
        if args[1].task.id == run_id and not gate.is_set():
            raise RuntimeDatabaseDeferred("control_fd_capacity", effect_scope="database_connection_admission",
                                          effect_outcome="not_started")
        return original(*args, **kwargs)

    monkeypatch.setattr(cancellation, "_close_authority", close)
    monkeypatch.setattr(cancellation, "SUBAGENT_STOP_REDO_BASE_SECONDS", 0.01)
    monkeypatch.setattr(cancellation, "SUBAGENT_STOP_REDO_MAX_SECONDS", 0.02)


def _wait_cleanup_confirmed(target_id):
    deadline = time.monotonic() + 10
    while stop_convergence._cleanup_unsettled(target_id) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not stop_convergence._cleanup_unsettled(target_id)


def test_deferred_child_redo_converges_to_an_accepted_completed_receipt(gateway, monkeypatch, tmp_path):
    agent, paths, _ = gateway
    child = _active_task_with_child(gateway)
    gate = threading.Event()
    _refuse_until(monkeypatch, child.id, gate)
    code, body = _control_stop(gateway, "stop-redo")
    operation_id = body["operation_id"]
    # 首次 POST：重做仍被拒绝，进程内清理没结束，回执如实停在收敛中（未确认、投递未知）。
    assert code == 202 and body["control_state"] == "stop_convergence_pending", body
    stored = read_json_file(_receipt_path(gateway, operation_id))
    assert stored["result"]["ok"] is False and stored["result"]["delivery_status"] == "unknown"
    assert stored["result"]["error_code"] == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert stored["result"]["details"][stop_convergence.STOP_REDO_PENDING_DETAIL] == "task"
    assert stored["stop_manifest"]["acted"]["roots"] == ["task"]

    gate.set()
    _wait_cleanup_confirmed("task")
    operations.drain_stop_obligations(agent, paths)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "completed", polled
    assert polled["ok"] is True and polled["delivery_status"] == "accepted" and "error_code" not in polled
    assert polled["details"]["convergence"]["proofs"] == _ALL_PROVEN
    assert stop_convergence.STOP_REDO_PENDING_DETAIL not in polled["details"]
    assert "已确认退出" in polled["message"] and _obligations(gateway) == []
    assert agent.subagents.load(child.id).status == "CANCELLED"
    receipt = operations.read_gateway_control_operation(paths, operation_id, read_only=True)
    assert receipt.result["ok"] is True and receipt.result["delivery_status"] == "accepted"
    assert "error_code" not in receipt.result
    # 同 ID 重试重放同一终态，HTTP 也按 completed + accepted 回 200。
    code, replayed = _control_stop(gateway, "stop-redo")
    assert code == 200 and replayed["control_state"] == "completed" and replayed["ok"] is True

    # IM 观察者第一次轮询就回送收敛后的结论并收口（投递目标换成飞书 open id，轮询到的回执投影原样不变）。
    worker, _pending, _current, attempts, messages, seen = delivery_case(
        tmp_path, monkeypatch, replace(receipt, user_id="ou_actor"))
    assert worker.run_once() == 1 and len(seen) == 1
    assert worker.store.terminal_receipt(operation_id)["disposition"] == "sent"
    assert worker.store.pending() == [] and len(attempts) == len(messages) == 1
    assert "已确认退出" in next(iter(messages.values()))[1]


def test_untracked_leftovers_never_let_the_stop_receipt_claim_completion(gateway, monkeypatch, tmp_path):
    _thread(gateway)
    untracked = {"session_id": "bg-untracked", "root_task_id": "gwreq-old", "run_id": "", "pid": 54321}
    frozen = SessionLeftoverStop(processes=(untracked,), failed=(
        {"session_id": "bg-untracked", "stopped": False, "reason": "scope_incomplete"},))
    assert frozen.unconfirmed
    monkeypatch.setattr(background_resource_report, "freeze_session_leftover_processes", lambda *_a, **_k: frozen)
    monkeypatch.setattr(background_resource_report, "cleanup_session_leftover_processes", lambda _frozen: [])
    code, body = _control_stop(gateway, "stop-leftovers")
    # 缺 run 归属的遗留进程没停、也不在 acted 里：其余目标（这里没有）全部退出也不能声称 completed。
    assert code == 202 and body["control_state"] == "physical_exit_unconfirmed", body
    assert body["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED" and body["delivery_status"] == "unknown"
    stored = read_json_file(_receipt_path(gateway, body["operation_id"]))
    assert stored["stop_manifest"]["acted_partial"] is True and stored["stop_manifest"]["acted"]["processes"] == []
    assert _obligations(gateway) == []
    # IM 观察者看到不会再变的未确认结论即收口，不永久轮询。
    receipt = operations.read_gateway_control_operation(gateway[1], body["operation_id"], read_only=True)
    worker, _pending, _current, attempts, _messages, _seen = delivery_case(tmp_path, monkeypatch, receipt)
    assert worker.run_once() == 0 and attempts == []
    assert worker.store.terminal_receipt(receipt.operation_id)["disposition"] == "unknown"
    assert worker.store.pending() == []


def test_unreadable_leftovers_never_let_the_stop_receipt_claim_completion(gateway, monkeypatch):
    agent, paths, _ = gateway
    _thread(gateway)

    def unreadable(*_args, **_kwargs):
        raise OSError("受控的遗留资源读取失败")

    monkeypatch.setattr(background_resource_report, "freeze_session_leftover_processes", unreadable)
    code, body = _control_stop(gateway, "stop-unreadable")
    operation_id = body["operation_id"]
    # 遗留资源读不出：一个都没停、也不知道有没有目标，回执如实收为退出未确认，不凭空的 acted 声称 completed。
    assert code == 202 and body["control_state"] == "physical_exit_unconfirmed", body
    assert body["ok"] is False and body["delivery_status"] == "unknown"
    assert body["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED" and "未执行停止" in body["message"]
    stored = read_json_file(_receipt_path(gateway, operation_id))
    assert stored["state"] == "physical_exit_unconfirmed" and stored["stop_manifest"]["acted_partial"] is True
    assert _obligations(gateway) == []
    # 车道、GET 与同 ID 重试之后也始终不会变成 completed。
    operations.drain_stop_obligations(agent, paths)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "physical_exit_unconfirmed", polled
    code, replayed = _control_stop(gateway, "stop-unreadable")
    assert code == 202 and replayed["control_state"] == "physical_exit_unconfirmed", replayed
    assert read_json_file(_receipt_path(gateway, operation_id))["state"] == "physical_exit_unconfirmed"


@pytest.mark.parametrize(("kind", "released"), [("stop", False), ("help", False), ("steer", True)])
def test_completed_receipt_with_unknown_delivery_closes_unless_steer(kind, released):
    store, sent = GatewayReplyDeliveryStore(None), []
    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: pytest.fail("wrong result route"),
        deliver_response=lambda record, text: sent.append((record, text)) is None,
        receipt_callbacks=GatewayReplyReceiptCallbacks(poll_control=lambda _: GatewayControlReceiptResult(
            control_state="completed", delivery_status="unknown", message="合成未知投递")))
    pending = PendingGatewayReply(request_id="", operation_id="op-original", receipt_id="op-original",
        control_kind=kind, channel="feishu", user_id="ou_actor", message_id="om_control",
        conversation_id="oc_group", watch_kind="control_receipt")
    worker.enqueue(pending)
    assert worker.run_once() == 0 and sent == []
    terminal = store.terminal_receipt(pending.operation_id)
    if released:
        # steer 在 completed 之后仍会对账投递，继续等待。
        assert terminal is None and len(store.pending()) == 1
    else:
        assert terminal["disposition"] == "unknown" and terminal["reason"] == f"control_{kind}_delivery_unknown"
        assert store.pending() == []


def test_cleanup_outcomes_evict_settled_entries_before_in_flight_ones(monkeypatch):
    monkeypatch.setattr(stop_convergence, "_CLEANUPS", OrderedDict())
    monkeypatch.setattr(stop_convergence, "_STOP_CLEANUP_OUTCOME_LIMIT_RECORDS", 2)
    stop_convergence.note_cleanup_started("in-flight")
    stop_convergence.note_cleanup_started("settled")
    stop_convergence.run_tracked_cleanup("settled", lambda: {"main": {"status": "not_selected"},
                                                             "children": {"ok": True}})
    stop_convergence.note_cleanup_started("newer")
    # 最早的在途项不让位给已结束项：退出证明仍能看到它没清理完。
    assert list(stop_convergence._CLEANUPS) == ["in-flight", "newer"]
    assert stop_convergence._cleanup_unsettled("in-flight")
    stop_convergence.note_cleanup_started("newest")
    # 全部在途时才淘汰最早的在途项。
    assert list(stop_convergence._CLEANUPS) == ["newer", "newest"]
    assert json.dumps(dict(stop_convergence._CLEANUPS)) == '{"newer": null, "newest": null}'
