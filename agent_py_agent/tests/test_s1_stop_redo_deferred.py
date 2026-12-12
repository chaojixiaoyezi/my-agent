"""S1 门：停止的子代理准备遇到可重试准入拒绝时，由锁外清理线程重做原冻结步骤，不扩大范围。"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import task_resources
from agent_py_agent.agent.conversation.task_resources import (
    FrozenTaskResources,
    cleanup_task_resources,
    freeze_task_resources,
)
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import control_service, stop_convergence
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    _GatewayRequestRecord,
)
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    RuntimeDatabaseRecoveryRequired,
)
from agent_py_agent.agent.subagents import cancellation
from agent_py_agent.agent.subagents.cancellation import (
    FrozenSubagentStops,
    cleanup_subagent_stops,
    deferrable_stop_error,
    prepare_subagent_stops,
    prepare_subagent_stops_for_cleanup,
)
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndexUnavailable,
)
from agent_py_agent.agent.tooling import process_resource_stop
from agent_py_agent.agent.tooling.process_session_cleanup import ProcessSessionCleanup
from agent_py_agent.tests.test_gateway_unpromoted_stop import _publish
from agent_py_agent.tests.test_gateway_unpromoted_stop import _stop as _stop_hot
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot
from agent_py_agent.tests.test_subagent_resource_stop import (
    _child,
    _record_cleanups,
    _request,
    _resource_scope,
)
from agent_py_agent.tests.test_task_resource_stop import _write
from agent_py_agent.tests.test_task_resource_stop import main_task as main_task

_PROVEN = {"proofs": dict.fromkeys(stop_convergence.STOP_PROOF_NAMES, True), "pending_count": 0, "pending": []}
_PENDING = {"proofs": {**_PROVEN["proofs"], "physical_exit": False}, "pending_count": 1,
            "pending": [{"kind": "root", "id": "task", "missing": ["physical_exit"]}]}
_MANIFEST = {"frozen_at": 1000.0, "complete": True}


def _admission_refusal():
    return RuntimeDatabaseDeferred("control_fd_capacity", effect_scope="database_connection_admission",
                                   effect_outcome="not_started")


def _refuse_once(monkeypatch, name, run_id, calls):
    original = getattr(cancellation, name)

    def wrapped(*args, **kwargs):
        request = args[1]
        calls.append(request.task.id)
        if request.task.id == run_id and calls.count(run_id) == 1:
            raise _admission_refusal()
        return original(*args, **kwargs)

    monkeypatch.setattr(cancellation, name, wrapped)


@pytest.fixture(autouse=True)
def _fast_redo(monkeypatch):
    monkeypatch.setattr(cancellation, "SUBAGENT_STOP_REDO_BASE_SECONDS", 0.01)


def test_redo_window_stays_inside_the_stop_convergence_deadline():
    # 重做窗口必须给最后一次清理留出时间；改动收敛期限时这条约束不能悄悄反转。
    assert 0 < stop_convergence.STOP_CHILD_REDO_WINDOW_SECONDS < stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS


def test_only_not_started_admission_refusals_and_index_gaps_are_deferrable():
    assert deferrable_stop_error(_admission_refusal())
    assert deferrable_stop_error(SubagentRunIndexUnavailable("pending canonical commits"))
    assert not deferrable_stop_error(RuntimeDatabaseDeferred("control_fd_capacity", effect_outcome="unknown"))
    assert not deferrable_stop_error(RuntimeDatabaseRecoveryRequired("corrupt", effect_outcome="not_started"))
    assert not deferrable_stop_error(OSError("controlled failure"))


def test_child_replacement_does_not_abort_an_independent_frozen_stop(main_task, monkeypatch):
    agent, _link, _record, scope, _store = main_task
    manager = agent.subagents
    original, sibling = _child(agent, scope), _child(agent, scope)
    _record_cleanups(monkeypatch)
    assert cleanup_subagent_stops(prepare_subagent_stops(agent, [_request(original)]))["ok"]
    successor = manager.lifecycle.prepare_runner_attempt(original.id)
    assert successor.runner_active_attempt_id != original.runner_active_attempt_id
    batch = prepare_subagent_stops_for_cleanup(agent, [_request(original), _request(sibling)])
    result = cleanup_subagent_stops(batch)
    assert not result["ok"] and [row["run_id"] for row in result["failed"]] == [original.id]
    assert [row["run_id"] for row in result["cancelled"]] == [sibling.id]
    assert manager.load(sibling.id).status == "CANCELLED"
    assert manager.load(original.id).runner_active_attempt_id == successor.runner_active_attempt_id


def test_deferred_authority_refusal_is_redone_and_the_whole_tree_converges(main_task, monkeypatch):
    agent, _link, _record, scope, store = main_task
    child = _child(agent, scope)
    grandchild = _child(agent, scope, parent_id=child.id)
    _write(store, _resource_scope(scope, child), "bg-child")
    _write(store, _resource_scope(scope, grandchild), "bg-grandchild")
    calls = []
    _refuse_once(monkeypatch, "_close_authority", grandchild.id, calls)
    batch = prepare_subagent_stops_for_cleanup(agent, [_request(agent.subagents.load(child.id))])
    assert batch.unconfirmed and not batch.failed and batch.redo is not None
    assert [row["run_id"] for row in batch.deferred] == [grandchild.id]
    assert agent.subagents.load(grandchild.id).status == "RUNNING"
    selected = _record_cleanups(monkeypatch)
    result = cleanup_subagent_stops(batch, redo_window_seconds=5.0)
    assert result["ok"] and result["redo_attempts"] == 1 and not result["failed"], result
    assert {row["run_id"] for row in result["cancelled"]} == {child.id, grandchild.id}
    assert set(selected) == {"bg-child", "bg-grandchild"}
    assert all(agent.subagents.load(run_id).status == "CANCELLED" for run_id in (child.id, grandchild.id))


def test_frozen_children_are_cleaned_before_the_redo_backoff(main_task, monkeypatch):
    agent, _link, _record, scope, store = main_task
    healthy, stuck = _child(agent, scope), _child(agent, scope)
    _write(store, _resource_scope(scope, healthy), "bg-healthy")
    events, original = [], cancellation._close_authority

    def close(*args, **kwargs):
        events.append(("authority", args[1].task.id))
        if args[1].task.id == stuck.id:
            raise _admission_refusal()
        return original(*args, **kwargs)

    def clean(_store, record):
        events.append(("clean", record["session_id"]))
        return ProcessSessionCleanup(record, True)

    monkeypatch.setattr(cancellation, "_close_authority", close)
    monkeypatch.setattr(process_resource_stop, "stop_process_session", clean)
    requests = [_request(agent.subagents.load(run_id)) for run_id in (healthy.id, stuck.id)]
    batch = prepare_subagent_stops_for_cleanup(agent, requests)
    assert [row["run_id"] for row in batch.deferred] == [stuck.id]
    events.clear()
    result = cleanup_subagent_stops(batch, redo_window_seconds=0.2)
    # 已冻结的健康孩子立即清理，之后才按退避重做仍被拒绝的那一个；窗口耗尽时它如实计入失败。
    assert events[0] == ("clean", "bg-healthy") and ("authority", stuck.id) in events[1:], events
    assert not result["ok"] and result["redo_attempts"] >= 1
    assert [row["run_id"] for row in result["failed"]] == [stuck.id]
    assert agent.subagents.load(healthy.id).status == "CANCELLED"
    assert agent.subagents.load(stuck.id).status == "RUNNING"


def test_default_callers_keep_retryable_refusals_as_failures(main_task, monkeypatch):
    agent, _link, _record, scope, _store = main_task
    child = _child(agent, scope)
    calls = []
    _refuse_once(monkeypatch, "_close_authority", child.id, calls)
    batch = prepare_subagent_stops(agent, [_request(agent.subagents.load(child.id))])
    assert batch.unconfirmed and batch.failed[0]["run_id"] == child.id and not batch.deferred
    assert not cleanup_subagent_stops(batch, redo_window_seconds=5.0)["ok"]
    # 开启了 defer 的批次在窗口为 0 时也不重做：仍待重做的步骤如实计入失败。
    calls.clear()
    deferred = prepare_subagent_stops_for_cleanup(agent, [_request(agent.subagents.load(child.id))])
    result = cleanup_subagent_stops(deferred)
    assert not result["ok"] and "redo_attempts" not in result
    assert [row["run_id"] for row in result["failed"]] == [child.id]
    assert agent.subagents.load(child.id).status == "RUNNING"


def test_projection_redo_after_a_committed_cancel_keeps_the_original_record(main_task, monkeypatch):
    agent, _link, _record, scope, _store = main_task
    child = _child(agent, scope)
    original_sync = cancellation._sync_cancelled_conversation_link
    syncs, logs = [], []

    def sync(agent_, task_id, status="cancelled"):
        syncs.append(task_id)
        if len(syncs) == 1:
            raise _admission_refusal()
        return original_sync(agent_, task_id, status)

    original_log = agent.subagents.actions._append_task_work_log
    monkeypatch.setattr(cancellation, "_sync_cancelled_conversation_link", sync)
    monkeypatch.setattr(agent.subagents.actions, "_append_task_work_log",
                        lambda task, message: (logs.append(message), original_log(task, message)))
    batch = prepare_subagent_stops_for_cleanup(agent, [_request(agent.subagents.load(child.id))])
    assert [row["context"] for row in batch.deferred] == ["subagent_stop.projection"]
    first = agent.subagents.load(child.id)
    assert first.status == "CANCELLED"
    record = dict(first.attributes["cancel_subagents"])
    _record_cleanups(monkeypatch)
    result = cleanup_subagent_stops(batch, redo_window_seconds=5.0)
    assert result["ok"] and result["redo_attempts"] == 1, result
    assert syncs == [child.id, child.id] and len(logs) == 1
    assert agent.subagents.load(child.id).attributes["cancel_subagents"] == record
    assert agent.conversation_store.tasks.load(child.id).status == "cancelled"


def test_redo_never_closes_an_attempt_resumed_after_the_first_freeze(main_task, monkeypatch):
    agent, _link, _record, scope, store = main_task
    child = _child(agent, scope)
    calls = []
    _refuse_once(monkeypatch, "_close_authority", child.id, calls)
    batch = prepare_subagent_stops_for_cleanup(agent, [_request(agent.subagents.load(child.id))])
    assert [row["run_id"] for row in batch.deferred] == [child.id]
    # 另一条路径先停下这一轮，任务随后恢复成新执行轮；旧 stop 的重做不得关闭新执行轮。
    assert cleanup_subagent_stops(prepare_subagent_stops(agent, [_request(agent.subagents.load(child.id))]))["ok"]
    resumed = agent.subagents.lifecycle.prepare_runner_attempt(child.id)
    _write(store, _resource_scope(scope, resumed), "bg-resumed")
    result = cleanup_subagent_stops(batch, redo_window_seconds=5.0)
    assert not result["ok"] and result["redo_attempts"] == 1
    assert [row["context"] for row in result["failed"]] == ["subagent_stop.authority"]
    assert agent.subagents.load(child.id).runner_active_attempt_id == resumed.runner_active_attempt_id
    assert not store.load("bg-resumed").record["stop_requested"]


def test_selection_redo_only_includes_runs_created_before_the_first_freeze(main_task, monkeypatch):
    agent, _link, _record, scope, _store = main_task
    child = _child(agent, scope)
    original = agent.subagent_run_ids_for_request
    selections = []

    def select(request_id):
        selections.append(request_id)
        if len(selections) == 1:
            raise SubagentRunIndexUnavailable("subagent run index has pending canonical commits in requested scope")
        return original(request_id)

    monkeypatch.setattr(agent, "subagent_run_ids_for_request", select)
    with agent.subagents.creation_guard():
        frozen = freeze_task_resources(agent, None, "request")
    assert frozen.unconfirmed and [row["context"] for row in frozen.children.deferred] == ["task_stop.children"]
    later = _child(agent, scope)
    _record_cleanups(monkeypatch)
    result = cleanup_task_resources(frozen, redo_window_seconds=5.0)
    assert result["children"]["ok"] and result["children"]["redo_attempts"] == 1, result
    assert [row["run_id"] for row in result["children"]["cancelled"]] == [child.id]
    assert agent.subagents.load(child.id).status == "CANCELLED"
    assert agent.subagents.load(later.id).status == "RUNNING"


def test_gateway_cleanup_worker_redoes_in_a_fresh_context(monkeypatch):
    observed, done = [], threading.Event()

    def cleanup(resources, *, redo_window_seconds=0.0):
        observed.append((resources, redo_window_seconds, sqlite_pool.capacity_class()))
        done.set()
        return {"main": {"status": "not_selected"}, "children": {"ok": True}}

    monkeypatch.setattr(task_resources, "cleanup_task_resources", cleanup)
    with sqlite_pool.sqlite_capacity_class("control"):
        control_service._cancel_request_execution("s1-redo-request", resources="frozen")
    assert done.wait(5)
    # 3.14t 的线程默认继承调用方 Context；清理线程必须回到普通车道，不占控制面保留额度。
    assert observed == [("frozen", stop_convergence.STOP_CHILD_REDO_WINDOW_SECONDS, "ordinary")]


def _exclusive_runner_stops(monkeypatch, agent, run_id, events):
    """把 run_id 冻结成已跑过工具的独占 runner；它的工具退出证明与真实实现一样只认 canonical 里的停止回执。"""
    original = cancellation.freeze_runner_stop

    def freeze(task, *args, **kwargs):
        if task.id != run_id:
            return original(task, *args, **kwargs)
        return cancellation.FrozenRunnerStop({"status": "cooperative_requested", "pid": 424242}, 424242, "birth",
                                             1.0, True, "", task.id, str(task.runner_active_attempt_id or ""), "s")

    def cleanup(stop):
        if stop.run_id != run_id:
            events.append(("runner", "other"))
            return {"status": "no_pid"}
        receipt = (agent.subagents.load(run_id).attributes.get("cancel_subagents") or {}).get("stop_receipt") or {}
        events.append(("runner", run_id))
        return {"status": "exited", "host_exited": True, "tools_exit_confirmed": receipt.get("run_id") == run_id}

    monkeypatch.setattr(cancellation, "freeze_runner_stop", freeze)
    monkeypatch.setattr(cancellation, "cleanup_runner_stop", cleanup)


def test_a_projection_pending_exclusive_runner_is_cleaned_after_its_receipt_is_written(main_task, monkeypatch):
    # Neon P1-1：投影在写停止回执之前被拒绝时，先清理会把独占 runner 的工具退出判成未确认；必须等投影重做写下回执。
    agent, _link, _record, scope, _store = main_task
    healthy, runner = _child(agent, scope), _child(agent, scope)
    events, calls, original_projection = [], [], cancellation._close_projection

    def projection(agent_, request, authority, **kwargs):
        events.append(("projection", request.task.id))
        calls.append(request.task.id)
        if request.task.id == runner.id and calls.count(runner.id) == 1:
            raise _admission_refusal()
        return original_projection(agent_, request, authority, **kwargs)

    monkeypatch.setattr(cancellation, "_close_projection", projection)
    _exclusive_runner_stops(monkeypatch, agent, runner.id, events)
    requests = [_request(agent.subagents.load(run_id)) for run_id in (healthy.id, runner.id)]
    batch = prepare_subagent_stops_for_cleanup(agent, requests)
    assert [row["context"] for row in batch.deferred] == ["subagent_stop.projection"]
    _record_cleanups(monkeypatch)
    events.clear()
    result = cleanup_subagent_stops(batch, redo_window_seconds=5.0)
    assert result["ok"] and result["redo_attempts"] == 1 and result["failed"] == [], result
    # 健康的兄弟不等重做；独占 runner 在投影重做之后才清理，且清理时已能读到停止回执。
    assert events.index(("runner", "other")) < events.index(("projection", runner.id)) < events.index(
        ("runner", runner.id)), events
    cancelled = {row["run_id"]: row for row in result["cancelled"]}
    assert cancelled[runner.id]["pid_report"]["tools_exit_confirmed"] is True
    assert cancelled[runner.id]["stop_receipt"]["run_id"] == runner.id


def test_a_held_runner_is_still_cleaned_when_its_projection_cannot_be_redone(main_task, monkeypatch):
    agent, _link, _record, scope, _store = main_task
    runner = _child(agent, scope)
    events = []

    def projection(agent_, request, authority, **kwargs):
        events.append(("projection", request.task.id))
        raise _admission_refusal() if len(events) == 1 else OSError("fixture: projection storage failure")

    monkeypatch.setattr(cancellation, "_close_projection", projection)
    _exclusive_runner_stops(monkeypatch, agent, runner.id, events)
    batch = prepare_subagent_stops_for_cleanup(agent, [_request(agent.subagents.load(runner.id))])
    _record_cleanups(monkeypatch)
    result = cleanup_subagent_stops(batch, redo_window_seconds=5.0)
    # 投影永久失败：物理清理照样做，结果如实未确认（投影失败 + 工具退出未证实）。
    assert ("runner", runner.id) in events and not result["ok"], result
    codes = {row.get("context") or row.get("error_code") for row in result["failed"]}
    assert {"subagent_stop.projection", "RUNNER_TOOL_EXIT_UNCONFIRMED"} <= codes, result["failed"]


def _wait_cleanup_settled(target_id):
    deadline = time.monotonic() + 10
    while stop_convergence._cleanup_blocker(target_id) is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    return stop_convergence._cleanup_blocker(target_id) is None


def _completed(result):
    return operations._stop_convergence_result(_MANIFEST, result, _PROVEN, "completed")


def test_only_deferred_separates_retryable_redo_from_permanent_failures():
    deferred = FrozenSubagentStops(deferred=({"run_id": "deferred"},))
    assert FrozenTaskResources(None, deferred).only_deferred
    assert not FrozenTaskResources(None, FrozenSubagentStops()).only_deferred
    # 同一批里另有永久失败、主资源或孩子资源冻结报错时，未确认不再只因待重做。
    assert not FrozenTaskResources(None, FrozenSubagentStops(
        failed=({"run_id": "permanent"},), deferred=deferred.deferred)).only_deferred
    broken = SimpleNamespace(background_freeze_error="OSError", pty_request_error="")
    assert not FrozenTaskResources(broken, deferred).only_deferred
    child = cancellation.FrozenSubagentStop({}, None, SimpleNamespace(background_freeze_error="", pty_request_error="OSError"))
    assert not FrozenTaskResources(None, FrozenSubagentStops((child,), deferred=deferred.deferred)).only_deferred


def test_redo_pending_stop_reports_success_only_once_converged(main_task, monkeypatch):
    agent, link, _record, scope, _store = main_task
    child = _child(agent, scope)
    calls = []
    _refuse_once(monkeypatch, "_close_authority", child.id, calls)
    _record_cleanups(monkeypatch)
    active = _GatewayRequestRecord(None, {
        "id": "task", "conversation_task_link_status": "active", "conversation_thread_id": link.thread_id,
    }, target_kind="task")
    result = control_service._stop_active_task(agent, active, GatewayControlScope("tester", "chat", "test-session"))
    assert not result.ok and result.delivery_status == "unknown"
    assert result.error_code == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert result.details == {stop_convergence.STOP_REDO_PENDING_DETAIL: "task"}
    # 锁外清理重做被拒绝的那一步并全部确认，退出证明不再等这次清理。
    assert _wait_cleanup_settled("task") and agent.subagents.load(child.id).status == "CANCELLED"
    pending = operations._stop_convergence_result(_MANIFEST, result.to_dict(), _PENDING, "stop_convergence_pending")
    # 收敛前如实未确认，标记原样保留；收为 completed 时才改报成功并去掉过时错误码。
    assert pending["ok"] is False and pending["error_code"] == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert pending["details"][stop_convergence.STOP_REDO_PENDING_DETAIL] == "task"
    completed = _completed(pending)
    assert completed["ok"] is True and completed["delivery_status"] == "accepted" and "error_code" not in completed
    assert stop_convergence.STOP_REDO_PENDING_DETAIL not in completed["details"]
    assert completed["request_id"] == "task" and "已确认退出" in completed["message"]
    assert _completed(completed) == completed


def test_permanent_child_failure_is_never_upgraded_to_success(main_task, monkeypatch):
    agent, link, _record, scope, _store = main_task
    child = _child(agent, scope)

    def refuse(*_args, **_kwargs):
        raise RuntimeDatabaseRecoveryRequired("corrupt", effect_outcome="not_started")

    monkeypatch.setattr(cancellation, "_close_authority", refuse)
    _record_cleanups(monkeypatch)
    active = _GatewayRequestRecord(None, {
        "id": "task", "conversation_task_link_status": "active", "conversation_thread_id": link.thread_id,
    }, target_kind="task")
    result = control_service._stop_active_task(agent, active, GatewayControlScope("tester", "chat", "test-session"))
    assert not result.ok and result.error_code == "TASK_RESOURCE_STOP_UNCONFIRMED" and result.details is None
    completed = _completed(result.to_dict())
    assert completed["ok"] is False and completed["delivery_status"] == "unknown"
    assert completed["error_code"] == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert agent.subagents.load(child.id).status == "RUNNING"


def test_unpromoted_main_marks_only_retryable_child_deferral(hot, monkeypatch):
    _publish(hot)
    child = _child(hot.agent, hot.scope)
    calls = []
    _refuse_once(monkeypatch, "_close_authority", child.id, calls)
    _record_cleanups(monkeypatch)
    result = _stop_hot(hot)
    assert not result.ok and result.delivery_status == "unknown"
    assert result.error_code == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert result.details == {stop_convergence.STOP_REDO_PENDING_DETAIL: "message"}
    assert _wait_cleanup_settled("message") and hot.agent.subagents.load(child.id).status == "CANCELLED"
    completed = _completed(result.to_dict())
    assert completed["ok"] is True and completed["delivery_status"] == "accepted" and "error_code" not in completed


@pytest.mark.parametrize("state", ["missing", None, False])
def test_redo_pending_upgrade_needs_this_process_to_confirm_the_cleanup(monkeypatch, state):
    cleanups = OrderedDict() if state == "missing" else OrderedDict({"t-redo": state})
    monkeypatch.setattr(stop_convergence, "_CLEANUPS", cleanups)
    result = {"kind": "stop", "ok": False, "message": "原执行轮已关闭，部分资源停止仍未确认；已选中的资源继续清理。",
              "request_id": "t-redo", "delivery_status": "unknown", "error_code": "TASK_RESOURCE_STOP_UNCONFIRMED",
              "details": {stop_convergence.STOP_REDO_PENDING_DETAIL: "t-redo"}}
    # 重启后只剩耐久事实（没登记）、仍在清理、重做窗口耗尽（未全部确认）：收为 completed 也不推断成功。
    completed = _completed(result)
    assert completed["ok"] is False and completed["delivery_status"] == "unknown"
    assert completed["error_code"] == "TASK_RESOURCE_STOP_UNCONFIRMED" and completed["message"] == result["message"]
    assert stop_convergence.STOP_REDO_PENDING_DETAIL not in completed["details"]
    cleanups["t-redo"] = True
    assert _completed(result)["ok"] is True
