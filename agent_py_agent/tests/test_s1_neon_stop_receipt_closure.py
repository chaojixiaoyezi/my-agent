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
from agent_py_agent.agent.gateway_parts import (
    background_resource_report,
    request_worker,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.subagents import cancellation
from agent_py_agent.agent.tooling import background_process_launch
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.tests.test_control_receipt_delivery_closure import delivery_case
from agent_py_agent.tests.test_r4_stop_prepared_recovery import _bound_request
from agent_py_agent.tests.test_s1_stop_obligation_self_heal import _Clock
from agent_py_agent.tests.test_session_stop_background_resources import _seed_running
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
    while stop_convergence._cleanup_blocker(target_id) is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stop_convergence._cleanup_blocker(target_id) is None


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


def test_session_stop_updates_initial_unknown_after_tracked_process_exits(gateway, monkeypatch, tmp_path):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    owner = str(agent.home_paths.owner_home_dir)
    entry = _seed_running(tmp_path, "bg-slow-exit", thread=thread.thread_id, owner=owner)
    store = ProcessSessionStore(process_session_store_root(tmp_path, owner))
    # 模拟已送达停止、进程尚未退出；登记、核证、持久回执、GET 与重放均走原路径。
    monkeypatch.setattr(background_resource_report, "cleanup_session_leftover_processes", lambda _frozen: [])
    body = {"scope": "session", "message_id": "stop-slow-exit"}
    code, first = _request(gateway, "POST", "/client/turn-stop", body)
    assert code == 202 and first["control_state"] == "stop_convergence_pending", first
    assert first["ok"] is False and first["pending_identity_checks"] == 1 and first["partial"]
    assert first["convergence"]["pending"][0]["id"] == entry["session_id"]

    stopped = store.load(entry["session_id"]).record
    assert stopped["stop_requested"]
    terminal = store.write({**stopped, "status": "exited", "exit_code": 0, "finished_at": time.time()})
    clock = _Clock()
    monkeypatch.setattr(stop_convergence, "time", clock)
    wait = operations.drain_stop_obligations(agent, paths)
    assert wait is not None and wait > 0
    status_url = f"/control-status/{first['operation_id']}"
    code, pending = _request(gateway, "GET", status_url)
    assert code == 200 and pending["control_state"] == "stop_convergence_pending"
    assert pending["details"]["convergence"]["proofs"]["physical_exit"] is False
    assert not (terminal.get("termination") or {}).get("cleanup")

    # 夹具只模拟已退出的两个 OS 实例；正式清理器负责核对原出生身份并提交退出凭证。
    from agent_py_agent.agent.tooling import process_session_cleanup as cleanup

    original = {(entry["pid"], entry["pid_birth_token"]), (entry["child_pid"], entry["child_pid_birth_token"])}
    observed = set()

    def instance_gone(pid, birth):
        assert (pid, birth) in original
        observed.add((pid, birth))
        return True

    with monkeypatch.context() as patch:
        patch.setattr(cleanup, "capture_process_birth_token", lambda _pid: "")
        patch.setattr(cleanup, "_process_instance_terminated", instance_gone)
        patch.setattr(cleanup, "terminate_process_tree", lambda *a, **kw: pytest.fail("不得向已经退出的实例发信号"))
        assert cleanup.stop_process_session(store, terminal).confirmed
    assert observed == original
    assert store.load(entry["session_id"]).record["termination"]["cleanup"]["confirmed"] is True
    clock.now += wait
    assert stop_convergence.due_stop_obligations(paths)[0] == [first["operation_id"]]
    assert operations.drain_stop_obligations(agent, paths) is None
    code, final = _request(gateway, "GET", status_url)
    assert final["operation_id"] == first["operation_id"]
    assert code == 200 and final["control_state"] == "completed" and final["ok"], final
    assert final["details"]["convergence"]["proofs"] == _ALL_PROVEN
    assert final["details"]["partial"] is False and final["details"]["pending_identity_checks"] == 0
    code, replay = _request(gateway, "POST", "/client/turn-stop", body)
    assert code == 200 and replay["ok"] and replay["partial"] is False and replay["pending_identity_checks"] == 0
    code, empty = _request(gateway, "POST", "/client/turn-stop", {**body, "message_id": "stop-after-exit"})
    assert empty["control_state"] == "completed" and empty["ok"] is False


def test_session_stop_waits_for_all_deferred_child_cleanups(gateway, monkeypatch):
    agent, paths, _ = gateway
    child = _active_task_with_child(gateway)
    release = threading.Event()
    _refuse_until(monkeypatch, child.id, release)
    body = {"scope": "session", "message_id": "session-redo"}
    try:
        code, first = _request(gateway, "POST", "/client/turn-stop", body)
        assert code == 202 and first["control_state"] == "stop_convergence_pending" and not first["ok"], first
        assert first["details"][stop_convergence.STOP_REDO_PENDING_DETAIL] == ["task"]
        assert first["pending_identity_checks"] == 1
    finally:
        release.set()
    _wait_cleanup_confirmed("task")
    operations.drain_stop_obligations(agent, paths)
    code, final = _request(gateway, "POST", "/client/turn-stop", body)
    assert code == 200 and final["ok"] and final["partial"] is False and final["pending_identity_checks"] == 0
    assert "error_code" not in final and final["convergence"]["proofs"] == _ALL_PROVEN


def test_session_stop_keeps_unverified_request_resources_separate_from_exit(gateway, monkeypatch):
    agent, paths, _ = gateway
    store = agent.conversation_store
    claim, _, _ = _bound_request(gateway, _thread(gateway))
    load = store.tasks.load
    checked = []

    def unreadable(task_id):
        # 只阻断中断后的原请求资源归属查询，保留受理清单与执行绑定。
        if task_id == claim.request_id and read_json_file(claim.path).get("cancel_requested"):
            checked.append(task_id)
            raise OSError("受控的原请求资源归属读取失败")
        return load(task_id)

    with monkeypatch.context() as patch:
        patch.setattr(store.tasks, "load", unreadable)
        code, first = _request(gateway, "POST", "/client/turn-stop",
                              {"scope": "session", "message_id": "stop-missing-resource-binding"})
    assert code == 202 and first["control_state"] != "completed"
    assert checked == [claim.request_id] and read_json_file(claim.path)["cancel_requested"] is True
    receipt = read_json_file(_receipt_path(gateway, first["operation_id"]))
    assert receipt["stop_manifest"]["acted"]["requests"] == [claim.request_id]
    assert receipt["stop_manifest"]["acted_partial"] and not receipt["result"]["ok"]
    assert receipt["result"]["error_code"] == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert receipt["result"]["delivery_status"] == "unknown"
    assert not receipt["result"]["details"]["convergence"]["proofs"]["physical_exit"]
    request_worker._finish_claimed_gateway_request(
        paths, claim.path, claim.request_id, {"id": claim.request_id, "status": "interrupted", "ok": False},
        conversation_store=store, execution_agent=agent,
        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
    )
    operations.drain_stop_obligations(agent, paths)
    _, settled = _request(gateway, "GET", f"/control-status/{first['operation_id']}")
    assert not claim.path.exists()
    assert settled["control_state"] == "physical_exit_unconfirmed" and settled["delivery_status"] == "unknown"
    assert settled["details"]["convergence"]["manifest_complete"] is False


def test_untracked_leftovers_never_let_the_stop_receipt_claim_completion(gateway, monkeypatch, tmp_path):
    thread = _thread(gateway)
    owner = str(gateway[0].home_paths.owner_home_dir)
    reserve = background_process_launch._reservation

    def reserve_untracked(request, session_id):
        record = reserve(request, session_id)
        return {**record, "execution_scope": {**record["execution_scope"], "run_id": ""}}

    with monkeypatch.context() as patch:
        patch.setattr(background_process_launch, "_reservation", reserve_untracked)
        entry = _seed_running(tmp_path, "bg-untracked", thread=thread.thread_id, owner=owner)
    record_path = ProcessSessionStore(process_session_store_root(tmp_path, owner)).record_path(entry["session_id"])
    before = record_path.read_bytes()
    code, first = _control_stop(gateway, "stop-leftovers")
    assert code == 202 and first["control_state"] == "stop_convergence_pending", first
    operation_id = first["operation_id"]
    stored = read_json_file(_receipt_path(gateway, operation_id))
    manifest = stored["stop_manifest"]
    assert manifest["candidates"]["processes"] == [entry["session_id"]] and manifest["acted"]["processes"] == []
    assert manifest["acted_partial"] is True and record_path.read_bytes() == before
    assert first["details"]["convergence"]["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
    # 过原期限后结清不可投递目标，不凭空给缺 run 归属的进程签发退出证明。
    clock = _Clock()
    clock.now = first["details"]["convergence"]["deadline_at"] + 1
    monkeypatch.setattr(operations, "time", clock)
    monkeypatch.setattr(stop_convergence, "time", clock)
    operations.drain_stop_obligations(gateway[0], gateway[1])
    code, body = _control_stop(gateway, "stop-leftovers")
    assert code == 202 and body["control_state"] == "physical_exit_unconfirmed", body
    assert body["operation_id"] == operation_id and body["delivery_status"] == "unknown"
    assert body["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED"
    assert body["details"]["convergence"]["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
    assert record_path.read_bytes() == before
    assert _obligations(gateway) == []
    # IM 观察者看到不会再变的未确认结论即收口，不永久轮询。
    receipt = operations.read_gateway_control_operation(gateway[1], body["operation_id"], read_only=True)
    worker, _pending, _current, attempts, messages, _seen = delivery_case(
        tmp_path, monkeypatch, replace(receipt, user_id="ou_actor"))
    assert worker.run_once() == 1 and worker.run_once() == 0
    assert len(attempts) == len(messages) == 1
    assert body["message"] in next(iter(messages.values()))[1]
    assert worker.store.terminal_receipt(receipt.operation_id)["disposition"] == "sent"
    assert worker.store.pending() == []


def test_unreadable_leftovers_never_let_the_stop_receipt_claim_completion(gateway, tmp_path):
    agent, paths, _ = gateway
    _thread(gateway)
    owner = str(agent.home_paths.owner_home_dir)
    records = ProcessSessionStore(process_session_store_root(tmp_path, owner))
    unreadable = records.record_path("bg-unreadable")
    unreadable.parent.mkdir(parents=True, exist_ok=True)
    unreadable.write_bytes(b'{"session_id":')
    code, body = _control_stop(gateway, "stop-unreadable")
    operation_id = body["operation_id"]
    # 遗留资源读不出：一个都没停、也不知道有没有目标，回执如实收为退出未确认，不凭空的 acted 声称 completed。
    assert code == 202 and body["control_state"] == "physical_exit_unconfirmed", body
    assert body["ok"] is False and body["delivery_status"] == "unknown"
    assert body["error_code"] == "STOP_PHYSICAL_EXIT_UNCONFIRMED" and "首次受理时目标清单不完整" in body["message"]
    convergence = body["details"]["convergence"]
    assert convergence["manifest_complete"] is False and convergence["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
    stored = read_json_file(_receipt_path(gateway, operation_id))
    assert stored["state"] == "physical_exit_unconfirmed"
    manifest = stored["stop_manifest"]
    assert manifest["complete"] is False and manifest["acted"]["processes"] == []
    assert manifest["fence_errors"]["process_inventory"] == "original_processes_unreadable"
    assert _obligations(gateway) == []
    # 车道、GET 与同 ID 重试之后也始终不会变成 completed。
    operations.drain_stop_obligations(agent, paths)
    code, polled = _request(gateway, "GET", f"/control-status/{operation_id}")
    assert code == 200 and polled["control_state"] == "physical_exit_unconfirmed", polled
    code, replayed = _control_stop(gateway, "stop-unreadable")
    assert code == 202 and replayed["control_state"] == "physical_exit_unconfirmed", replayed
    assert read_json_file(_receipt_path(gateway, operation_id))["state"] == "physical_exit_unconfirmed"
    assert unreadable.read_bytes() == b'{"session_id":'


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
    if kind == "stop":
        assert worker.run_once() == 1 and worker.run_once() == 0
        assert [text for _, text in sent] == ["合成未知投递"]
        assert store.terminal_receipt(pending.operation_id)["disposition"] == "sent"
        assert store.pending() == []
        return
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
    assert stop_convergence._cleanup_blocker("in-flight") is not None
    stop_convergence.note_cleanup_started("newest")
    # 全部在途时才淘汰最早的在途项。
    assert list(stop_convergence._CLEANUPS) == ["newer", "newest"]
    assert json.dumps(dict(stop_convergence._CLEANUPS)) == '{"newer": null, "newest": null}'
