"""用实际请求归档、任务链接与 RuntimeDB 验证停止和新执行轮的交错。"""
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_turn_params
from agent_py_agent.agent.conversation import input_dependencies, task_resources
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts import (
    control_operation_service,
    control_service,
    request_worker,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts.control_operation_service import _stop_convergence_state
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.request_binding import persist_gateway_request_task_binding
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.runtime_db.run_cancellation import (
    RuntimeCancellationConflict,
    RuntimeCancellationTarget,
)
from agent_py_agent.tests.test_gateway_unpromoted_stop import _publish
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot


@pytest.fixture
def linked_stop(hot):
    assert _publish(hot)
    return _freeze_linked_stop(hot)


def _freeze_linked_stop(hot):
    store = hot.agent.conversation_store
    store.tasks.bind({"task_id": "task", "thread_id": hot.scope.thread_id, "status": "active"})
    assert persist_gateway_request_task_binding(
        hot.path, "message", thread_id=hot.scope.thread_id, task_id="task", task_path="",
    )
    live = control_service._GatewayRequestRecord(hot.path, read_json_file(hot.path))
    active = control_service._linked_active_task_record(hot.agent, live, hot.control_scope, "task")
    assert active is not None
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] and "task" in manifest["candidates"]["roots"]
    return live, active, manifest


def _stop(hot, linked, *, live_window=False):
    live, active, manifest = linked
    with stop_convergence.stop_targets_scope(manifest) as targets:
        if live_window:
            result = control_service._stop_live_window_request(hot.agent, hot.paths, live, hot.control_scope)
        else:
            result = control_service._stop_active_task(hot.agent, active, hot.control_scope)
    manifest.update(acted=stop_convergence.acted_lists(targets), acted_partial=targets.partial)
    return result, manifest


def _commit_terminal(hot):
    request_worker._finish_claimed_gateway_request(
        hot.paths, hot.path, "message",
        {"id": "message", "status": "interrupted", "ok": False, "response": "已中断"},
        conversation_store=hot.agent.conversation_store, execution_agent=hot.agent,
    )
    assert not hot.path.exists()
    assert (hot.paths.terminal / "message.json").is_file()


@pytest.mark.parametrize(("live_window", "reattach"), [(False, False), (True, False), (True, True)])
def test_terminal_commits_before_binding_read(hot, linked_stop, monkeypatch, live_window, reattach):
    ready = Event()
    finished = Event()
    prepare = control_service._prepare_main_task_stop
    current = {}

    def scheduled_prepare(*args):
        # 等待归档时还没有获取创建锁，归档线程可以按原顺序完成。
        ready.set()
        assert finished.wait(10), "归档没有完成"
        return prepare(*args)

    def complete():
        try:
            assert ready.wait(5), "停止没有到达 binding 读取"
            assert read_json_file(hot.path)["cancel_requested"] is True
            _commit_terminal(hot)
            if reattach:
                row = hot.repo.create_attempt(hot.record["agent_run_id"])
                assert row["attempt_generation"] == 2
                current.update(dict(row))
        finally:
            finished.set()

    monkeypatch.setattr(control_service, "_prepare_main_task_stop", scheduled_prepare)
    with ThreadPoolExecutor(max_workers=1) as pool:
        finishing = pool.submit(complete)
        result, manifest = _stop(hot, linked_stop, live_window=live_window)
        finishing.result(timeout=5)

    assert result.ok, result
    assert hot.agent.conversation_store.tasks.load("task").status == "interrupted"
    assert manifest["acted"]["roots"] == ["task"]
    attempt_id = (current if reattach else hot.record)["attempt_id"]
    assert hot.repo.get_attempt(attempt_id)["status"] == "cancelled"
    events = hot.repo.events_for_attempt(attempt_id)
    assert any(event["event_type"] == "agent_run.completed"
               and event["payload"].get("runtime_reason") == "conversation_user_stop" for event in events)


def test_background_reattach_after_stop_cannot_allocate_attempt(hot, linked_stop, monkeypatch):
    fresh = control_service._fresh_stop_runtime_binding

    def read_after_commit(record, scope):
        _commit_terminal(hot)
        return fresh(record, scope)

    monkeypatch.setattr(control_service, "_fresh_stop_runtime_binding", read_after_commit)
    result, _ = _stop(hot, linked_stop, live_window=True)
    run = hot.record["agent_run_id"]
    with hot.repo.transaction() as connection:
        before = connection.execute("SELECT COUNT(*) FROM agent_attempts WHERE agent_run_id=?", (run,)).fetchone()[0]
    started = hot.repo.events_for_agent_run(run, event_type="agent_run.started")
    with pytest.raises(InterruptedError, match="当前任务已停止，未创建新执行轮"):
        Context().run(_bind_main_agent_turn_params, hot.agent, "", RunParams(run_id="main", task_id="task"))
    with hot.repo.transaction() as connection:
        assert connection.execute("SELECT COUNT(*) FROM agent_attempts WHERE agent_run_id=?", (run,)).fetchone()[0] == before
    assert hot.repo.events_for_agent_run(run, event_type="agent_run.started") == started
    assert result.ok


def test_authority_close_conflict_still_transitions_link_and_freezes_children(hot, monkeypatch):
    run = hot.record["agent_run_id"]
    attempt = hot.repo.create_attempt(run)
    assert hot.repo.has_active_exec_lock(run)
    child = hot.agent.subagents.create_run(goal="待执行", parent_id="task", root_id="task", depth=1, role="worker")
    # 停止只接受已发布的当前执行轮，先持久化绑定再冻结原目标。
    assert hot.writer.bind_runtime_authority({
        "invocation_run_id": "message", "task_id": "task", "run_id": "main",
        "agent_run_id": run, "attempt_id": attempt["attempt_id"],
    })
    linked_stop = _freeze_linked_stop(hot)
    freeze = hot.agent.prepare_request_subagent_stop
    calls = []
    statuses = []

    def reject_close(*args, **kwargs):
        statuses.append(hot.agent.conversation_store.tasks.load("task").status)
        raise RuntimeCancellationConflict(
            RuntimeCancellationTarget("task", "main", run, attempt["attempt_id"]), "test_conflict",
        )

    def observe_freeze(*args, **kwargs):
        calls.append(args)
        return freeze(*args, **kwargs)

    monkeypatch.setattr(task_resources, "close_main_task_authority", reject_close)
    monkeypatch.setattr(hot.agent, "prepare_request_subagent_stop", observe_freeze)
    result, manifest = _stop(hot, linked_stop)
    assert statuses == ["interrupted"]
    assert hot.agent.conversation_store.tasks.load("task").status == "interrupted"
    assert calls == [("task",)]
    assert hot.agent.subagents.load(child.id).status == "CANCELLED"
    assert result.error_code == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert result.message == "本轮已请求中断，但任务资源停止结果尚未确认。"
    assert result.details is None
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert _stop_convergence_state(manifest, proof) != "completed"
    assert not proof["proofs"]["physical_exit"] and not proof["proofs"]["capacity_released"]


def test_residual_preparation_fault_marks_partial_and_reports_once(hot, linked_stop, monkeypatch, capsys):
    def unavailable(*args):
        raise OSError("synthetic guard error")

    monkeypatch.setattr(hot.agent.conversation_store.goals, "transition_guard", unavailable)
    result, manifest = _stop(hot, linked_stop)
    assert result.error_code == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert hot.agent.conversation_store.tasks.load("task").status == "active"
    assert manifest["acted_partial"] and manifest["acted"]["roots"] == []
    reports = [line for line in capsys.readouterr().err.splitlines()
               if line.startswith("[gateway-side-effect-error] ") and "prepare_main_task_stop" in line]
    assert len(reports) == 1 and "OSError" in reports[0]
    # 归档处理请求以验证即使已动作的运输目标全部退出，也不能凭空证明根任务停止。
    _commit_terminal(hot)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert not proof["converged"]
    assert {"kind": "root", "id": "task", "missing": [
        "cancel_delivered", "physical_exit", "terminal_committed", "capacity_released",
    ]} in proof["pending"]
    deadline = manifest["frozen_at"] + stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS
    now = deadline - 1
    with monkeypatch.context() as clock:
        clock.setattr(control_operation_service, "time", SimpleNamespace(time=lambda: now))
        assert _stop_convergence_state(manifest, proof) == "stop_convergence_pending"
        now = deadline
        assert _stop_convergence_state(manifest, proof) == "physical_exit_unconfirmed"


def test_exact_root_binding_survives_redundant_lookup_contention(hot, linked_stop, monkeypatch):
    scope = replace(hot.control_scope, metadata={
        "stop_scope": "session", "target_thread_ids": [hot.scope.thread_id],
    })

    def busy(*_args):
        raise RuntimeDatabaseDeferred("sqlite_connection_capacity_database")

    with monkeypatch.context() as patch:
        patch.setattr(hot.repo, "main_agent_run_for_task", busy)
        patch.setattr(hot.repo, "get_agent_run", busy)
        manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, scope, prepare_fence=True)
    assert manifest["complete"] and "fence_errors" not in manifest, manifest
    assert manifest["stop_attempts"] == [[hot.scope.thread_id, hot.record["agent_run_id"], hot.record["attempt_id"]]]
    published = stop_convergence.publish_stop_manifest(hot.agent, hot.paths, scope, manifest, "root-busy-test")
    assert published["frozen_at"] and published["complete"], published


def test_empty_frozen_process_set_skips_unnecessary_protection_read(hot, monkeypatch):
    def busy(*_args):
        raise RuntimeDatabaseDeferred("sqlite_connection_capacity_database")

    monkeypatch.setattr(control_service, "_session_protected_task_ids", busy)
    command = parse_conversation_control("/stop")
    candidates = {kind: [] for kind in stop_convergence.STOP_TARGET_KINDS}
    with stop_convergence.stop_targets_scope({"candidates": candidates}):
        response = control_service._stop_session_leftovers(hot.agent, hot.control_scope, command)
    assert not response.error_code and response.delivery_status != "unknown"


@pytest.mark.parametrize("successor", [False, True])
def test_stopped_exact_root_retries_only_original_empty_input_deadline(hot, linked_stop, monkeypatch, successor):
    _, active, _ = linked_stop
    hot.repo.upsert_wake(root_task_id="task", root_thread_id=hot.scope.thread_id,
                        kind="task_input_deadline", next_due_at=time.time() + 60)
    original_deadlines = hot.repo.input_deadline_wakes("task")
    assert len(original_deadlines) == 1
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepare_fence=True)
    manifest = stop_convergence.publish_stop_manifest(hot.agent, hot.paths, hot.control_scope, manifest, "input-busy-test")
    schedule = input_dependencies.InputDependencyAccess.schedule
    attempted = []

    def busy_once(access, task_id):
        attempted.append(task_id)
        if len(attempted) == 1:
            raise RuntimeDatabaseDeferred("sqlite_connection_capacity_database")
        return schedule(access, task_id)

    monkeypatch.setattr(input_dependencies.InputDependencyAccess, "schedule", busy_once)
    with stop_convergence.stop_targets_scope(manifest) as targets:
        outcome = control_service._stop_active_task(hot.agent, active, hot.control_scope)
    manifest = stop_convergence.merge_stop_input_cleanup({**manifest, "acted": stop_convergence.acted_lists(targets)}, targets)
    assert outcome.ok and not targets.partial and attempted == ["task"]
    assert manifest["pending_input_cleanup"] == [["task", hot.scope.thread_id, "main"]]
    assert hot.agent.conversation_store.tasks.load("task").status == "interrupted"
    _commit_terminal(hot)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert not proof["converged"] and not proof["proofs"]["terminal_committed"]
    if successor:
        next_attempt = hot.repo.create_attempt(hot.record["agent_run_id"])
    updated = stop_convergence.refresh_stop_input_cleanup(hot.agent, hot.control_scope, manifest, expired=False)
    assert "pending_input_cleanup" not in updated
    if successor:
        assert not updated["complete"] and attempted == ["task"]
        assert hot.repo.get_attempt(next_attempt["attempt_id"])["status"] == "running"
        assert hot.repo.input_deadline_wakes("task") == original_deadlines
    else:
        assert updated["complete"] and attempted == ["task", "task"]
        assert hot.repo.input_deadline_wakes("task") == []
