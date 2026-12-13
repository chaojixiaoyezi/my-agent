"""C1：/stop 关闭原执行权时遇到可重试的连接准入拒绝，登记为停止义务，由停止车道按冻结的精确代次重做并收敛。"""
from __future__ import annotations

import errno
import json
import sqlite3
import time
from collections import OrderedDict
from contextvars import Context
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import input_dependencies, store_tasks, task_resources
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import control_service, stop_convergence
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_binding import (
    GatewayTaskBindingWriter,
    gateway_runtime_authority,
    persist_gateway_request_task_binding,
)
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    RuntimeDatabaseRecoveryRequired,
)
from agent_py_agent.agent.runtime_db.run_cancellation import (
    RuntimeCancellationConflict,
    RuntimeCancellationTarget,
    cancel_runtime_run,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling import process_resource_stop
from agent_py_agent.agent.tooling.process_session_cleanup import ProcessSessionCleanup
from agent_py_agent.agent.tooling.pty_sessions import pty_session_registry
from agent_py_agent.tests.test_gateway_conversation_control import _reconcile_legacy_processing
from agent_py_agent.tests.test_gateway_unpromoted_stop import _publish
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot
from agent_py_agent.tests.test_s1_stop_obligation_self_heal import _Clock
from agent_py_agent.tests.test_stop_authority_closure import _commit_terminal
from agent_py_agent.tests.test_task_resource_stop import _write

_REDO = stop_convergence.STOP_REDO_PENDING_DETAIL


def _refusal():
    return RuntimeDatabaseDeferred("control_fd_capacity", effect_scope="database_connection_admission",
                                   effect_outcome="not_started")


def _refuse(monkeypatch, owner, name, *, times=1, error=_refusal):
    original = getattr(owner, name)
    calls = []

    def refused(*args, **kwargs):
        calls.append(args)
        if times is None or len(calls) <= times:
            raise error()
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, refused)
    return calls


def _record_stops(monkeypatch):
    """不碰真实进程：记下被停止的托管会话，并把未启动子进程的预留登记收为终态（与真实清理完成后的登记一致）。"""
    stopped = []

    def stop(store, record):
        stopped.append(record["session_id"])
        with store.transaction() as transaction:
            current = transaction.load(str(record["session_id"]))
            transaction.write({**current, "status": "not_started", "stop_requested": True, "finished_at": time.time(),
                               "termination": {"cleanup": {"confirmed": True, "instances": [],
                                                           "tree_observation_complete": True}}})
        return ProcessSessionCleanup(record, True)

    monkeypatch.setattr(process_resource_stop, "stop_process_session", stop)
    return stopped


@pytest.fixture
def env(hot, monkeypatch):
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 0.2)
    ensure_gateway_folders(hot.paths)
    assert _publish(hot)
    # hot 夹具直接落盘旧 processing 原件，先由真实启动核对发布队列覆盖。
    _reconcile_legacy_processing(hot.paths)
    hot.cleaned = _record_stops(monkeypatch)
    return hot


def _link_task(hot):
    hot.agent.conversation_store.tasks.bind({"task_id": "task", "thread_id": hot.scope.thread_id, "status": "active"})
    assert persist_gateway_request_task_binding(
        hot.path, "message", thread_id=hot.scope.thread_id, task_id="task", task_path="",
    )


def _stop(hot, **metadata):
    scope = replace(hot.control_scope, metadata={**hot.control_scope.metadata, "message_id": "stop-c1", **metadata})
    return operations.execute_gateway_control_operation(
        hot.agent, hot.paths, parse_conversation_control("/stop"), scope, command_text="/stop",
    )


def _drive(hot, operation_id, *, until, limit=15.0):
    deadline = time.monotonic() + limit
    receipt = operations.read_gateway_control_operation(hot.paths, operation_id)
    while not until(receipt) and time.monotonic() < deadline:
        operations.drain_stop_obligations(hot.agent, hot.paths)
        time.sleep(0.05)
        receipt = operations.read_gateway_control_operation(hot.paths, operation_id)
    return receipt


def _redo_keys(result):
    keys = result["details"][_REDO]
    return [keys] if isinstance(keys, str) else keys


def _attempt_status(hot):
    return hot.repo.get_attempt(hot.record["attempt_id"])["status"]


def _restart(monkeypatch):
    # 进程重启只留下磁盘上的回执与义务：本进程清理登记表和义务索引一并丢弃。
    monkeypatch.setattr(stop_convergence, "_CLEANUPS", OrderedDict())
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})


def test_one_refused_close_is_redone_by_the_stop_lane_and_converges(env, monkeypatch):
    hot = env
    _link_task(hot)
    _write(hot.store, hot.scope, "bg-main")
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority")

    first = _stop(hot)
    manifest = first.stop_manifest
    assert first.state == "stop_convergence_pending", first.result
    assert "acted_partial" not in manifest and manifest["acted"]["roots"] == ["task"]
    assert manifest["pending_authority_close"] == [{
        "target": "task", "mode": "promoted", "thread_id": hot.scope.thread_id, "task_id": "task",
        "agent_run_id": hot.record["agent_run_id"], "attempt_id": hot.record["attempt_id"],
        "link_status": "interrupted", "input_cleanup": False, "process_session_ids": None,
    }]
    assert _redo_keys(first.result) == ["task/authority_close"]
    assert hot.agent.conversation_store.tasks.load("task").status == "interrupted"
    assert _attempt_status(hot) == "running" and hot.cleaned == []

    _commit_terminal(hot)
    final = _drive(hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert final.state == "completed", (final.stop_manifest, final.result["details"]["convergence"])
    assert len(closes) == 2 and hot.cleaned == ["bg-main"]
    assert _attempt_status(hot) == "cancelled"
    assert "pending_authority_close" not in final.stop_manifest and "acted_partial" not in final.stop_manifest
    assert final.result["ok"] is True and "error_code" not in final.result


def _observe(monkeypatch, owner, name):
    original = getattr(owner, name)
    calls = []

    def observed(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, observed)
    return calls


@pytest.mark.parametrize("input_refusals", [1, 2])
def test_close_and_input_cleanup_refused_in_one_stop_still_converge(env, monkeypatch, input_refusals):
    hot = env
    _link_task(hot)
    _write(hot.store, hot.scope, "bg-main")
    hot.repo.upsert_wake(root_task_id="task", root_thread_id=hot.scope.thread_id,
                         kind="task_input_deadline", next_due_at=time.time() + 60)
    assert len(hot.repo.input_deadline_wakes("task")) == 1
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority")
    schedules = _refuse(monkeypatch, input_dependencies.InputDependencyAccess, "schedule", times=input_refusals)
    freezes = _observe(monkeypatch, process_resource_stop, "freeze_process_stop")
    submissions = _observe(monkeypatch, control_service, "_cancel_request_execution")

    first = _stop(hot)
    [entry] = first.stop_manifest["pending_authority_close"]
    assert entry["input_cleanup"] is True and "acted_partial" not in first.stop_manifest
    assert _redo_keys(first.result) == ["task/authority_close"]

    _commit_terminal(hot)
    final = _drive(hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert final.state == "completed", final.result
    assert len(closes) == 2 and len(schedules) == input_refusals + 1
    assert hot.repo.input_deadline_wakes("task") == [] and _attempt_status(hot) == "cancelled"
    assert not {"pending_authority_close", "pending_input_cleanup", "acted_partial"} & final.stop_manifest.keys()
    # 关闭与主资源冻结只重做一次；仍忙的输入清理只单独续核，不再关闭、冻结或二次提交主资源清理。
    assert len(freezes) == 1 and hot.cleaned == ["bg-main"]
    assert [args[0] for args, _ in submissions].count("task/authority_close") == 1


def test_both_deferred_redo_keys_are_reported_and_both_gate_completion(env, monkeypatch):
    hot = env
    _link_task(hot)
    _write(hot.store, hot.scope, "bg-main")
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority")
    selections = _refuse(monkeypatch, hot.agent, "prepare_request_subagent_stop")

    first = _stop(hot)
    assert first.state == "stop_convergence_pending", first.result
    assert _redo_keys(first.result) == ["task/authority_close", "task"]
    assert "acted_partial" not in first.stop_manifest and first.stop_manifest["pending_authority_close"]

    _commit_terminal(hot)
    final = _drive(hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert final.state == "completed", final.result
    assert len(closes) == 2 and len(selections) == 2 and hot.cleaned == ["bg-main"]
    assert stop_convergence.cleanup_confirmed("task") and stop_convergence.cleanup_confirmed("task/authority_close")
    assert final.result["ok"] is True and "error_code" not in final.result


def test_after_restart_an_unknown_child_redo_keeps_the_stop_from_completing(env, monkeypatch):
    hot = env
    _link_task(hot)
    _write(hot.store, hot.scope, "bg-main")
    _refuse(monkeypatch, task_resources, "close_main_task_authority")
    _refuse(monkeypatch, hot.agent, "prepare_request_subagent_stop")
    first = _stop(hot)
    assert _redo_keys(first.result) == ["task/authority_close", "task"]
    _commit_terminal(hot)
    deadline = time.monotonic() + 10
    while not stop_convergence.cleanup_confirmed("task") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert stop_convergence.cleanup_confirmed("task")

    # 重启后旧进程的子代重做登记不复存在：未知不能当成没有阻塞。
    _restart(monkeypatch)
    context = Context()
    interim = context.run(_drive, hot, first.operation_id, limit=10, until=lambda receipt: (
        "pending_authority_close" not in receipt.stop_manifest
        and stop_convergence.cleanup_confirmed("task/authority_close")))
    for _ in range(3):
        context.run(operations.drain_stop_obligations, hot.agent, hot.paths)
        interim = operations.read_gateway_control_operation(hot.paths, first.operation_id)
    assert interim.state == "stop_convergence_pending", interim.result
    assert interim.result["ok"] is False and hot.cleaned == ["bg-main"]
    pending = interim.result["details"]["convergence"]["pending"]
    assert {"kind": "cleanup", "id": "task", "missing": ["physical_exit", "capacity_released"],
            "reasons": ["resource_cleanup_unconfirmed"]} in pending
    assert not any(item["id"] == "task/authority_close" for item in pending)

    # 正对照：只差的就是这一个子代重做键。
    stop_convergence._CLEANUPS["task"] = True
    final = context.run(_drive, hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert final.state == "completed", final.result


def test_a_non_retryable_refusal_in_the_redo_fails_closed_at_once_with_its_reason(env, monkeypatch):
    hot = env
    _link_task(hot)
    errors = iter([_refusal(), RuntimeDatabaseDeferred("physical_close_unconfirmed", effect_outcome="not_started")])
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority", times=2, error=lambda: next(errors))
    first = _stop(hot)
    assert first.stop_manifest["pending_authority_close"]
    _commit_terminal(hot)

    final = _drive(hot, first.operation_id, until=lambda receipt: "pending_authority_close" not in receipt.stop_manifest)
    assert len(closes) == 2, "a non-retryable refusal must not be retried"
    assert final.stop_manifest["fence_errors"]["authority_close"] == "physical_close_unconfirmed"
    assert final.stop_manifest["complete"] is False and final.state != "completed"
    assert final.result["ok"] is False and _attempt_status(hot) == "running"


def test_a_refusal_that_outlasts_the_late_proof_window_fails_closed(env, monkeypatch):
    hot = env
    _link_task(hot)
    clock = _Clock()
    monkeypatch.setattr(stop_convergence, "time", clock)
    monkeypatch.setattr(operations, "time", clock)
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority", times=None)

    first = _stop(hot)
    manifest = first.stop_manifest
    assert manifest["pending_authority_close"] and "acted_partial" not in manifest
    _commit_terminal(hot)
    origin = manifest["stop_started_at"]
    window_end = operations._stop_first_delivery_deadline(manifest)
    assert window_end > origin + stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS

    clock.now = origin + stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS + 1
    operations.drain_stop_obligations(hot.agent, hot.paths)
    interim = operations.read_gateway_control_operation(hot.paths, first.operation_id)
    assert interim.state == "physical_exit_unconfirmed" and interim.stop_manifest["pending_authority_close"]
    assert operations._stop_needs_drive(interim) and len(closes) >= 2

    clock.now = window_end + 1
    operations.drain_stop_obligations(hot.agent, hot.paths)
    final = operations.read_gateway_control_operation(hot.paths, first.operation_id)
    assert final.state == "physical_exit_unconfirmed", final.result
    assert final.stop_manifest["pending_authority_close"] == manifest["pending_authority_close"]
    assert "authority_close" not in final.stop_manifest.get("fence_errors", {})
    assert not operations._stop_manifest_exact(final.stop_manifest)
    assert final.result["details"]["convergence"]["manifest_complete"] is False
    assert operations._stop_needs_drive(final) and len(closes) >= 3
    assert _attempt_status(hot) == "running"


def test_unpromoted_close_refusal_raises_nothing_and_sibling_stops_still_run(env, monkeypatch):
    hot = env
    _write(hot.store, hot.scope, "bg-main")
    _write(hot.store, replace(hot.scope, root_task_id="other-task"), "bg-neighbor")
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority")

    # 整会话停止在同一轮里还要清理会话遗留进程：拒绝不能中断这一轮。
    first = _stop(hot, stop_scope="session", target_thread_ids=[hot.scope.thread_id])
    assert first.state == "stop_convergence_pending", (first.state, first.result)
    assert "bg-neighbor" in hot.cleaned and "acted_partial" not in first.stop_manifest
    [entry] = first.stop_manifest["pending_authority_close"]
    assert (entry["target"], entry["mode"], entry["task_id"]) == ("message", "unpromoted", "task")
    assert (entry["agent_run_id"], entry["attempt_id"]) == (hot.record["agent_run_id"], hot.record["attempt_id"])

    _commit_terminal(hot)
    final = _drive(hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert final.state == "completed", final.result
    assert len(closes) == 2 and sorted(set(hot.cleaned)) == ["bg-main", "bg-neighbor"]
    assert _attempt_status(hot) == "cancelled"


_PERMANENT = {
    "recovery_required": lambda: RuntimeDatabaseRecoveryRequired("integrity_check_failed"),
    "structural": lambda: sqlite3.DatabaseError("database disk image is malformed"),
    "effect_unknown": lambda: RuntimeDatabaseDeferred("control_fd_capacity", effect_outcome="unknown"),
    "not_retryable": lambda: RuntimeDatabaseDeferred("physical_close_unconfirmed", effect_outcome="not_started"),
    "conflict": lambda: RuntimeCancellationConflict(RuntimeCancellationTarget("task", "main", "r", "a"), "test_conflict"),
}


def _frozen_stop(hot):
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepare_fence=True)
    identity = [hot.scope.thread_id, hot.record["agent_run_id"], hot.record["attempt_id"]]
    assert identity in manifest["stop_attempts"] and manifest["thread_ids"] == [hot.scope.thread_id]
    return manifest


def _direct_stop(hot, manifest, promoted):
    live = control_service._GatewayRequestRecord(hot.path, read_json_file(hot.path))
    with stop_convergence.stop_targets_scope(manifest) as targets:
        if promoted:
            active = control_service._linked_active_task_record(hot.agent, live, hot.control_scope, "task")
            result = control_service._stop_active_task(hot.agent, active, hot.control_scope)
        else:
            result = control_service._stop_live_window_request(hot.agent, hot.paths, live, hot.control_scope)
    return result, targets


@pytest.mark.parametrize("promoted", [True, False])
@pytest.mark.parametrize("error", ["refusal", *_PERMANENT])
def test_only_retryable_unstarted_refusals_take_the_deferred_path(env, monkeypatch, promoted, error):
    hot = env
    if promoted:
        _link_task(hot)
    manifest = _frozen_stop(hot)
    _refuse(monkeypatch, task_resources, "close_main_task_authority", error=_PERMANENT.get(error, _refusal))
    result, targets = _direct_stop(hot, manifest, promoted)
    target = "task" if promoted else "message"
    assert result.error_code == "TASK_RESOURCE_STOP_UNCONFIRMED" and result.delivery_status == "unknown"
    if error == "refusal":
        assert result.details == {_REDO: f"{target}/authority_close"}
        assert list(targets.pending_authority_close) == [target] and not targets.partial
        return
    assert result.details is None and targets.pending_authority_close == {}
    # 已晋升根上的库错误仍按原规则记部分停止；冲突与未晋升路径不在此处记（由外层停止汇总记）。
    assert targets.partial is (promoted and error != "conflict")
    if promoted:
        assert result.message == "本轮已请求中断，但任务资源停止结果尚未确认。"


def test_unpromoted_refusal_outside_a_frozen_stop_is_reported_not_raised(env, monkeypatch):
    hot = env
    _refuse(monkeypatch, task_resources, "close_main_task_authority")
    live = control_service._GatewayRequestRecord(hot.path, read_json_file(hot.path))
    result = control_service._stop_live_window_request(hot.agent, hot.paths, live, hot.control_scope)
    assert result.error_code == "TASK_RESOURCE_STOP_UNCONFIRMED" and result.details is None


def test_restart_converges_a_persisted_deferral(env, monkeypatch):
    hot = env
    _link_task(hot)
    _write(hot.store, hot.scope, "bg-main")
    _refuse(monkeypatch, task_resources, "close_main_task_authority")
    first = _stop(hot)
    assert first.stop_manifest["pending_authority_close"]
    _commit_terminal(hot)

    _restart(monkeypatch)
    final = Context().run(_drive, hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert final.state == "completed", final.result
    assert hot.cleaned == ["bg-main"] and _attempt_status(hot) == "cancelled"


def test_a_legacy_untyped_partial_stays_unconfirmed_even_when_every_proof_holds(env, monkeypatch):
    hot = env
    _link_task(hot)
    _refuse(monkeypatch, task_resources, "close_main_task_authority")
    first = _stop(hot)
    # 旧版本留下的回执：没有类型化的延后登记，只有无类型的 acted_partial。
    legacy = {**first.stop_manifest, "acted_partial": True}
    legacy.pop("pending_authority_close")
    operations._stop_receipt_write(hot.paths, replace(first, stop_manifest=legacy))
    _commit_terminal(hot)
    cancel_runtime_run(hot.repo, RuntimeCancellationTarget(
        "task", "main", hot.record["agent_run_id"], hot.record["attempt_id"],
    ), reason="conversation_user_stop", source="conversation_control")

    _restart(monkeypatch)
    final = Context().run(_drive, hot, first.operation_id,
                          until=lambda receipt: receipt.state != "stop_convergence_pending")
    for _ in range(3):
        final = _stop(hot)
    assert final.state == "physical_exit_unconfirmed", final.result
    assert final.stop_manifest["acted_partial"] is True
    assert final.result["details"]["convergence"]["proofs"] == dict.fromkeys(stop_convergence.STOP_PROOF_NAMES, True)
    payload = operations.gateway_control_operation_status_payload(final)
    assert payload["details"]["convergence"]["manifest_missing"] == ["acted_target_coverage"]
    assert "实际处理的目标" in payload["message"] and payload["delivery_status"] == "unknown"


def test_first_claim_process_selection_is_persisted_and_used_by_a_fresh_context(env, monkeypatch):
    hot = env
    thread, run, attempt = hot.scope.thread_id, hot.record["agent_run_id"], hot.record["attempt_id"]
    _write(hot.store, hot.scope, "bg-main")
    manifest = _frozen_stop(hot)
    manifest["activated_first_claims"] = {
        "message": [thread, "transport", "claim", run, attempt, time.time(), {"run_id": "main", "processes": ["bg-main"]}],
    }
    _refuse(monkeypatch, task_resources, "close_main_task_authority")
    live = control_service._GatewayRequestRecord(hot.path, read_json_file(hot.path))
    binding = gateway_runtime_authority(live.payload, "message")
    with stop_convergence.stop_targets_scope(manifest) as targets:
        assert stop_convergence.first_claim_stop_process_ids("message") == frozenset({"bg-main"})
        result = control_service._stop_unpromoted_main(hot.agent, live, hot.control_scope, binding, "")
    assert result.details == {_REDO: "message/authority_close"}
    merged = stop_convergence.merge_stop_input_cleanup(manifest, targets)
    persisted = json.loads(json.dumps(merged["pending_authority_close"]))
    assert persisted == [{
        "target": "message", "mode": "unpromoted", "thread_id": thread, "task_id": "task",
        "agent_run_id": run, "attempt_id": attempt, "link_status": "", "input_cleanup": False,
        "process_session_ids": ["bg-main"],
    }]

    frozen = []
    original = process_resource_stop.freeze_process_stop

    def observe(scope, **kwargs):
        frozen.append((scope, kwargs))
        return original(scope, **kwargs)

    monkeypatch.setattr(process_resource_stop, "freeze_process_stop", observe)
    _restart(monkeypatch)
    # 新调用上下文里没有首领进程选择的 ContextVar，重做只能用落盘的 ID。
    refreshed = Context().run(stop_convergence.refresh_stop_authority_close, hot.agent, hot.control_scope,
                              {**merged, "pending_authority_close": persisted}, expired=False)
    assert "pending_authority_close" not in refreshed and "authority_close" not in refreshed.get("fence_errors", {})
    [(scope, kwargs)] = frozen
    assert kwargs == {"session_ids": frozenset({"bg-main"})} and scope.attempt_id == attempt
    assert _attempt_status(hot) == "cancelled"


def test_promotion_by_the_original_worker_inside_the_window_is_closed_not_rejected(env, monkeypatch):
    hot = env
    manifest = _frozen_stop(hot)
    _refuse(monkeypatch, task_resources, "close_main_task_authority")
    result, targets = _direct_stop(hot, manifest, promoted=False)
    assert result.details == {_REDO: "message/authority_close"}
    merged = stop_convergence.merge_stop_input_cleanup(manifest, targets)
    # 原 worker 在重做前以同一精确代次晋升了持久任务。
    hot.agent.conversation_store.tasks.bind({"task_id": "task", "thread_id": hot.scope.thread_id, "status": "active"})
    refreshed = stop_convergence.refresh_stop_authority_close(hot.agent, hot.control_scope, merged, expired=False)
    assert "pending_authority_close" not in refreshed and "authority_close" not in refreshed.get("fence_errors", {})
    assert hot.agent.conversation_store.tasks.load("task").status == "interrupted"
    assert _attempt_status(hot) == "cancelled"


def test_a_successor_attempt_is_a_conflict_not_a_new_target(env, monkeypatch):
    hot = env
    _link_task(hot)
    manifest = _frozen_stop(hot)
    _refuse(monkeypatch, task_resources, "close_main_task_authority")
    _result, targets = _direct_stop(hot, manifest, promoted=True)
    merged = stop_convergence.merge_stop_input_cleanup(manifest, targets)
    assert merged["pending_authority_close"]
    # 原 attempt 结束后后台换代：重做不能改投新代次。
    cancel_runtime_run(hot.repo, RuntimeCancellationTarget(
        "task", "main", hot.record["agent_run_id"], hot.record["attempt_id"],
    ), reason="test_rotation", source="test")
    successor = hot.repo.create_attempt(hot.record["agent_run_id"])
    refreshed = stop_convergence.refresh_stop_authority_close(hot.agent, hot.control_scope, merged, expired=False)
    assert refreshed["fence_errors"]["authority_close"] == "original_attempt_changed"
    assert "pending_authority_close" not in refreshed and refreshed["complete"] is False
    assert hot.repo.get_attempt(successor["attempt_id"])["status"] == "running"


def test_a_refused_runner_inventory_read_stays_pending_instead_of_failing(hot, monkeypatch):
    assert _publish(hot)
    _link_task(hot)
    hot.agent.subagents.create_run(goal="待执行", parent_id="task", root_id="task", depth=1, role="worker")
    reads = _refuse(monkeypatch, hot.repo, "agent_run_for_run_id")
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert reads, "runner freeze never read the child run"
    assert manifest["pending_runner_freeze"] is True, manifest.get("fence_errors")
    assert "runner_freeze" not in manifest.get("fence_errors", {})
    retried = stop_convergence.refresh_stop_runner_freeze(hot.agent, hot.control_scope, manifest)
    assert "pending_runner_freeze" not in retried and "runner_freeze" not in retried.get("fence_errors", {})


# 以下三项是 C1 独立复核后的补正（A6b）。


@pytest.mark.parametrize("refusals", [1, None])
def test_a_deferred_close_requests_the_task_terminal_stop_at_first_delivery(env, monkeypatch, refusals):
    hot = env
    _link_task(hot)
    _write(hot.store, hot.scope, "bg-main")
    terminals = []
    monkeypatch.setattr(pty_session_registry, "request_stop", lambda **kwargs: terminals.append(kwargs) or ())
    clock = _Clock()
    if refusals is None:
        monkeypatch.setattr(stop_convergence, "time", clock)
        monkeypatch.setattr(operations, "time", clock)
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority", times=refusals)

    first = _stop(hot)
    assert first.stop_manifest["pending_authority_close"] and "acted_partial" not in first.stop_manifest
    assert _redo_keys(first.result) == ["task/authority_close"]
    # 重做可能整窗拿不到准入：首次投递就按原 task/thread 请求回收终端，不访问数据库。
    assert [(call["thread_id"], call["task_id"], call.get("run_id", "")) for call in terminals] == [
        (hot.scope.thread_id, "task", "")]
    _commit_terminal(hot)

    if refusals is None:
        clock.now = operations._stop_first_delivery_deadline(first.stop_manifest) + 1
        operations.drain_stop_obligations(hot.agent, hot.paths)
        final = operations.read_gateway_control_operation(hot.paths, first.operation_id)
        assert final.stop_manifest["pending_authority_close"] == first.stop_manifest["pending_authority_close"]
        assert operations._stop_needs_drive(final) and len(closes) >= 2
        assert final.state == "physical_exit_unconfirmed" and len(terminals) == 1
        return
    final = _drive(hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert final.state == "completed" and final.result["ok"] is True, final.result
    assert len(closes) == 2 and hot.cleaned == ["bg-main"] and _attempt_status(hot) == "cancelled"
    # 重做冻结主资源时按原 run/attempt 再请求一次；首次的请求不影响收敛。
    assert len(terminals) == 2 and terminals[1]["task_id"] == "task" and terminals[1]["run_id"]


@pytest.fixture
def same_id(tmp_path, monkeypatch):
    """请求以自身 ID 绑定主执行身份，尚未晋升持久任务（冻结时只是请求候选）。"""
    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 0.2)
    agent = SimpleAgent(AgentConfig(
        model_backend="echo", my_agent_home=str(tmp_path / "home"), gateway_per_user_owner_scoping=False,
    ), tmp_path)
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    ensure_gateway_folders(paths)
    conversation = {"channel": "chat", "channel_conversation_id": "session", "channel_user_id": "tester",
                    "canonical_user_id": "tester"}
    thread = agent.conversation_store.threads.get_or_create(conversation)
    path = paths.processing / "message.json"
    write_json_file(path, {
        "id": "message", "status": "processing", "turn_phase": "open", "user_id": "tester",
        "execution_attempt_id": "transport", "conversation": conversation,
        "metadata": {"user_id": "tester", "channel": "chat"},
    })
    repo = agent.subagents.runtime_db
    record = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id, conversation_task_id="message", run_id="main",
        thread_id=thread.thread_id, role="main",
    )
    assert GatewayTaskBindingWriter(path, "message", execution_attempt_id="transport").bind_runtime_authority({
        "invocation_run_id": "message", "task_id": "message", "run_id": "main",
        "agent_run_id": record["agent_run_id"], "attempt_id": record["attempt_id"],
    })
    return SimpleNamespace(agent=agent, paths=paths, path=path, record=record, repo=repo, thread=thread,
                           control_scope=control_service.GatewayControlScope("tester", "chat", "session"))


def test_a_request_promoted_to_the_same_task_after_the_freeze_defers_its_refused_close(same_id, monkeypatch):
    hot = same_id
    freeze = stop_convergence.freeze_stop_manifest

    def freeze_then_promote(*args, **kwargs):
        manifest = freeze(*args, **kwargs)
        # 原 worker 在冻结之后、关闭之前把请求以同一 ID 晋升为持久任务。
        hot.agent.conversation_store.tasks.bind({"task_id": "message", "thread_id": hot.thread.thread_id,
                                                 "status": "active"})
        return manifest

    monkeypatch.setattr(stop_convergence, "freeze_stop_manifest", freeze_then_promote)
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority")
    scope = replace(hot.control_scope, metadata={**hot.control_scope.metadata, "message_id": "stop-same-id"})
    first = operations.execute_gateway_control_operation(
        hot.agent, hot.paths, parse_conversation_control("/stop"), scope, command_text="/stop",
    )
    manifest = first.stop_manifest
    assert manifest["candidates"]["roots"] == [] and "message" in manifest["candidates"]["requests"]
    assert "acted_partial" not in manifest, first.result
    assert manifest["pending_authority_close"] == [{
        "target": "message", "mode": "promoted", "thread_id": hot.thread.thread_id, "task_id": "message",
        "agent_run_id": hot.record["agent_run_id"], "attempt_id": hot.record["attempt_id"],
        "link_status": "cancelled", "input_cleanup": False, "process_session_ids": None,
    }]
    assert _redo_keys(first.result) == ["message/authority_close"]

    _commit_terminal(hot)
    final = _drive(hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert final.state == "completed" and final.result["ok"] is True, final.result
    assert len(closes) == 2 and hot.repo.get_attempt(hot.record["attempt_id"])["status"] == "cancelled"
    assert hot.agent.conversation_store.tasks.load("message").status == "cancelled"


def test_a_request_candidate_entry_without_an_exact_frozen_attempt_is_rejected(same_id):
    hot = same_id
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepare_fence=True)
    thread, run, attempt = hot.thread.thread_id, hot.record["agent_run_id"], hot.record["attempt_id"]
    assert [thread, run, attempt] in manifest["stop_attempts"] and "message" in manifest["candidates"]["requests"]
    entry = {"target": "message", "mode": "promoted", "thread_id": thread, "task_id": "message",
             "agent_run_id": run, "attempt_id": attempt, "link_status": "cancelled", "input_cleanup": False,
             "process_session_ids": None}
    assert stop_convergence._valid_authority_close_entry(manifest, entry)
    # 请求候选不能像已冻结的根那样留空代次，也不能带冻结范围之外的代次。
    assert not stop_convergence._valid_authority_close_entry(manifest, {**entry, "agent_run_id": "", "attempt_id": ""})
    assert not stop_convergence._valid_authority_close_entry(manifest, {**entry, "attempt_id": "other-attempt"})
    assert not stop_convergence._valid_authority_close_entry(manifest, {**entry, "target": "other", "task_id": "other"})


def test_a_transient_task_link_read_failure_in_the_redo_stays_pending(env, monkeypatch):
    hot = env
    _link_task(hot)
    _write(hot.store, hot.scope, "bg-main")
    closes = _refuse(monkeypatch, task_resources, "close_main_task_authority")
    first = _stop(hot)
    assert first.stop_manifest["pending_authority_close"]
    _commit_terminal(hot)

    link_path = hot.agent.conversation_store.tasks.storage.task_path("task")
    real_read_text, redo = Path.read_text, control_service._redo_stop_authority_close
    armed, faults = [], []

    def read_text(self, *args, **kwargs):
        if armed and self == link_path:
            armed.clear()
            faults.append(self)
            raise OSError(errno.EMFILE, "Too many open files")
        return real_read_text(self, *args, **kwargs)

    def redo_with_cold_link(owner, entry, attempts):
        if not faults:
            # 链接缓存已被淘汰，本次重做须回盘读取，正好遇上描述符耗尽。
            store_tasks._TASK_LINK_CACHE.pop(str(link_path), None)
            armed.append(True)
        try:
            return redo(owner, entry, attempts)
        finally:
            armed.clear()

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(control_service, "_redo_stop_authority_close", redo_with_cold_link)
    final = _drive(hot, first.operation_id, until=lambda receipt: receipt.state == "completed")
    assert faults == [link_path]
    assert final.state == "completed" and final.result["ok"] is True, final.result
    assert "authority_close" not in final.stop_manifest.get("fence_errors", {})
    assert len(closes) == 2 and hot.cleaned == ["bg-main"] and _attempt_status(hot) == "cancelled"


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("takeover", [False, True])
def test_foreground_root_admission_refusal_survives_transport_exit(tmp_path, monkeypatch, channel, takeover):
    from agent_py_agent.tests.test_gateway_conversation_control import (
        _bind_live_main_request,
        _hold_foreground_lane,
    )

    monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 0.2)
    base = SimpleAgent(AgentConfig(
        model_backend="echo", my_agent_home=str(tmp_path / "home"), gateway_per_user_owner_scoping=True,
    ), tmp_path)
    paths = gateway_paths(base)
    ensure_gateway_folders(paths)
    scope = control_service.GatewayControlScope("tester", channel, "session")
    owner = control_service.resolve_gateway_scope_agent(base, scope)
    assert (owner is base) == (channel == "chat")
    path = paths.processing / "message.json"
    write_json_file(path, {
        **control_service._scope_request_payload(scope), "id": "message", "status": "processing", "turn_phase": "open",
        "attempts": 1, "lease_epoch": 1,
    })
    _hold_foreground_lane(base, path)
    _bind_live_main_request(owner, path)
    _reconcile_legacy_processing(paths)
    store = owner.conversation_store
    thread = store.threads.get_or_create(read_json_file(path)["conversation"])
    store.tasks.bind({"task_id": "message", "thread_id": thread.thread_id, "status": "active"})
    repo = owner.subagents.runtime_db
    prepare = control_service._prepare_main_task_stop
    refused = []

    def prepare_busy(*args):
        if refused:
            return prepare(*args)
        with monkeypatch.context() as patch:
            calls = _refuse(patch, repo, "main_agent_run_for_task", error=lambda: RuntimeDatabaseDeferred(
                "sqlite_connection_capacity_database", effect_scope="database_connection_admission",
                effect_outcome="not_started",
            ))
            try:
                return prepare(*args)
            finally:
                refused.extend(calls)

    monkeypatch.setattr(control_service, "_prepare_main_task_stop", prepare_busy)
    hot = SimpleNamespace(agent=base, paths=paths, path=path, control_scope=scope)
    first = _stop(hot, stop_scope="thread", target_thread_ids=[thread.thread_id])
    assert refused and first.stop_manifest["candidates"]["roots"] == ["message"], first.result
    assert first.stop_manifest["acted"]["requests"] == ["message"]
    assert first.stop_manifest["acted"]["roots"] == []
    assert first.stop_manifest["stop_roots"] == ["message"] and first.stop_manifest["pending_first_delivery"]
    assert not first.stop_manifest.get("acted_partial")
    if takeover:
        binding = gateway_runtime_authority(read_json_file(path), "message")
        run, attempt = binding["agent_run_id"], binding["attempt_id"]
        cancel_runtime_run(repo, RuntimeCancellationTarget("message", binding["run_id"], run, attempt),
                           reason="stop", source="gateway")
        assert repo.get_attempt(attempt)["status"] == "cancelled"
    _commit_terminal(SimpleNamespace(agent=owner, paths=paths, path=path))
    if takeover:
        # 原代收到停止并已退出，下一条用户输入在停止车道复核前接管了同一主任务。
        successor = repo.create_attempt(run, invocation_source="gateway")
        assert store.tasks.load("message").status == "active"
        # 别的操作即使选择了相同请求，也不能借用这份补证。
        other = replace(scope, metadata={"message_id": "unrelated-stop"})
        check = stop_convergence.outstanding_stop_scope(
            base, paths, other, first.stop_manifest, first.stop_manifest["acted"],
        )
        assert not check["candidates"]["roots"]
        assert check["_unavailable_deliveries"]["root_delivery"] == "original_identity_unavailable"
        from agent_py_agent.agent.gateway_parts import background_resource_report

        processes = [{"root_task_id": "message", "attempt_id": successor["attempt_id"], "session_id": "later"}]
        monkeypatch.setattr(background_resource_report, "list_running_background_processes", lambda _: (processes, []))
    _restart(monkeypatch)
    final = Context().run(_drive, hot, first.operation_id, until=lambda row: (
        row.state != "stop_convergence_pending" or "root_delivery" in row.stop_manifest.get("fence_errors", {})
    ))
    proof = final.result["details"]["convergence"]
    assert final.state == "completed" and final.result["ok"], (final.stop_manifest, proof)
    assert proof["manifest_complete"] and proof["proofs"] == dict.fromkeys(stop_convergence.STOP_PROOF_NAMES, True)
    assert final.stop_manifest["acted"]["roots"] == ["message"]
    if takeover:
        # 与后继同根的原代进程仍然阻断退出证明，缺失尝试身份也不能当成后继。
        for original in (attempt, ""):
            processes.append({"root_task_id": "message", "attempt_id": original, "session_id": "earlier"})
            causes = {}
            scope_for_stop = replace(scope, metadata={"message_id": "stop-c1"})
            pending = stop_convergence._owner_missing_proofs(
                base, paths, scope_for_stop, final.stop_manifest, final.stop_manifest["acted"], causes)
            assert pending and "managed_process_running" in causes["root", "message"]
            processes.pop()
        assert repo.get_attempt(successor["attempt_id"])["status"] == "running"
        assert store.tasks.load("message").status == "active"
    else:
        assert store.tasks.load("message").status != "active"
