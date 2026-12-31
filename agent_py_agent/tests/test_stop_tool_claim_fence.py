"""验证停止冻结与新工具领取的真实 SQLite 提交顺序及后继执行隔离。"""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Event

import pytest

from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.operations import RuntimeStopFenced
from agent_py_agent.tests.test_gateway_unpromoted_stop import _publish
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _obligations,
    _queued,
    _receipt_path,
    _request,
    _stop,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway
from agent_py_agent.tests.test_tool_operation_managed_gate import (
    _direct_register_chain,
    _gate_call,
    _managed_chain,
    _params,
    _PathWriteTool,
    _repo,
    _store,
    _traced_call,
    runtime_snapshot_for_tools,
)


def test_stop_between_preflight_and_managed_claim_rejects_child(hot, tmp_path, monkeypatch):
    assert _publish(hot)
    child = hot.repo.record_run_creation(owner_id=hot.agent.home_paths.owner_id, run_id="child",
                                        role="assistant", parent_run_id="main")
    tool = _PathWriteTool("managed_write")
    agent = _managed_chain(hot.repo, _store(tmp_path), [tool], tmp_path)
    snapshot = runtime_snapshot_for_tools({"managed_write": tool}, run_id="child")
    params = _params(run_id="child", task_id="task", snapshot=snapshot)
    call = _gate_call(run_id="child", attempt_id=child["attempt_id"], snapshot=snapshot,
                      tool_name="managed_write")
    reached, proceed = Event(), Event()
    original_claim = ManagedOperationStore.claim_tool_operation

    def held_claim(store, request):
        reached.set()
        assert proceed.wait(10)
        return original_claim(store, request)

    monkeypatch.setattr(ManagedOperationStore, "claim_tool_operation", held_claim)
    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(_traced_call, agent, params, call)
        try:
            assert reached.wait(10)
            prepared = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepare_fence=True)
            assert prepared["stop_attempts"] == [[hot.scope.thread_id, hot.record["agent_run_id"], hot.record["attempt_id"]]]
            sealed = stop_convergence.publish_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepared, "stop-1")
            assert sealed["frozen_at"] > 0
        finally:
            proceed.set()
        result = future.result().result
    assert (result.error_code, result.handler_executed, result.effect_outcome) == ("CANCELLED", False, "not_started")
    assert tool.calls == 0 and hot.repo.operations_for_attempt(child["attempt_id"]) == []
    with pytest.raises(RuntimeStopFenced):
        hot.repo.record_run_creation(owner_id=hot.agent.home_paths.owner_id, run_id="late-child",
                                     role="assistant", parent_run_id="main")


def test_committed_tool_replays_but_new_claim_and_delayed_start_are_cancelled(tmp_path):
    repo = _repo(tmp_path)
    run, attempt = _direct_register_chain(repo, "root", task_id="task")
    tool = _PathWriteTool("managed_write")
    agent = _managed_chain(repo, _store(tmp_path), [tool], tmp_path)
    snapshot = runtime_snapshot_for_tools({"managed_write": tool}, run_id="root")
    params = _params(run_id="root", task_id="task", snapshot=snapshot)
    call = _gate_call(run_id="root", tool_name="managed_write", snapshot=snapshot, attempt_id=attempt)
    prior = _traced_call(agent, params, call).result
    claimed = repo.create_tool_operation(agent_run_id=run, attempt_id=attempt, operation_type="earlier")
    roots = [["thread-root", run, attempt]]
    repo.publish_thread_stop(roots, "stop-2")
    replay = _traced_call(agent, params, call).result
    assert prior.ok and replay.ok and replay.output == prior.output and tool.calls == 1
    with pytest.raises(RuntimeStopFenced):
        repo.mark_operation_executing(claimed["operation_id"])
    with pytest.raises(RuntimeStopFenced):
        repo.create_tool_operation(agent_run_id=run, attempt_id=attempt, operation_type="late")
    with pytest.raises(RuntimeStopFenced):
        repo.create_attempt(run)
    assert repo.settle_agent_run(agent_run_id=run, attempt_id=attempt, status="cancelled")["settled"]
    new = repo.create_attempt(run)
    repo.publish_thread_stop(roots, "stop-2")
    assert repo.create_tool_operation(agent_run_id=run, attempt_id=new["attempt_id"], operation_type="next")["status"] == "CLAIMED"
    other = repo.record_run_creation(owner_id="owner-a", conversation_task_id="other", thread_id="thread-root",
                                     run_id="sibling", role="main")
    assert repo.create_tool_operation(agent_run_id=other["agent_run_id"], attempt_id=other["attempt_id"],
                                      operation_type="sibling")["status"] == "CLAIMED"
    with repo.transaction() as conn:
        conn.execute("DELETE FROM agent_attempts WHERE attempt_id=?", (attempt,))
        assert not conn.execute("SELECT 1 FROM thread_stop_fences WHERE attempt_id=?", (attempt,)).fetchone()


def test_other_turn_snapshot_does_not_close_live_turn(hot):
    assert _publish(hot)
    scope = replace(hot.control_scope, metadata={"expected_turn_id": "different-turn"})
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, scope, prepare_fence=True)
    assert not manifest["stop_attempts"]
    stop_convergence.publish_stop_manifest(hot.agent, hot.paths, scope, manifest, "stop-3")
    assert hot.repo.create_tool_operation(agent_run_id=hot.record["agent_run_id"], attempt_id=hot.record["attempt_id"],
                                         operation_type="still-current")["status"] == "CLAIMED"


def test_stop_before_first_authority_publication_cancels_only_original_request(hot):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_turn_params

    prepared = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepare_fence=True)
    assert prepared["stop_attempts"] == [] and prepared["stop_requests"] == ["message"]
    started, release = Event(), Event()

    def late_bind():
        started.set()
        assert release.wait(10)
        return _bind_main_agent_turn_params(hot.agent, "测试", RunParams(
            request_id="message", run_id="late-root", task_id="late-task",
            task_attributes={"conversation_thread_id": hot.scope.thread_id},
            conversation_task_binding_callback=hot.writer))

    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(late_bind)
        try:
            assert started.wait(10)
            stop_convergence.publish_stop_manifest(hot.agent, hot.paths, hot.control_scope, prepared, "stop-pending")
        finally:
            release.set()
        with pytest.raises(InterruptedError):
            future.result()
    late = hot.repo.agent_run_for_run_id("late-root")
    assert hot.repo.current_attempt(late["agent_run_id"])["status"] == "cancelled"
    assert hot.repo.operations_for_attempt(late["current_attempt_id"]) == []
    with pytest.raises(RuntimeStopFenced):
        hot.repo.create_tool_operation(agent_run_id=late["agent_run_id"], attempt_id=late["current_attempt_id"],
                                      operation_type="post-stop")


def test_old_runtime_schema_upgrades_and_preserves_claims(tmp_path, monkeypatch):
    from agent_py_agent.agent.runtime_db import schema
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    with monkeypatch.context() as old_version:
        old_version.setattr(schema, "_BASE_RUNTIME_SQL", tuple(
            stmt for stmt in schema._BASE_RUNTIME_SQL
            if not any(name in stmt for name in ("thread_stop_fences", "idx_agent_runs_active_tree"))
        ))
        old = RuntimeRepository(tmp_path / "runtime.db")
        run, attempt = _direct_register_chain(old, "old", task_id="task")
        with old.transaction() as conn:
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='thread_stop_fences'").fetchone()
    current = RuntimeRepository(old.db_path)
    assert current.create_tool_operation(agent_run_id=run, attempt_id=attempt, operation_type="before")["status"] == "CLAIMED"
    current.publish_thread_stop([["thread-old", run, attempt]], "stop")
    with pytest.raises(RuntimeStopFenced):
        current.create_tool_operation(agent_run_id=run, attempt_id=attempt, operation_type="after")


@pytest.mark.parametrize("initial", ["pending", "running"])
def test_stopped_active_child_cannot_swap_or_reactivate_attempt(hot, initial):
    child = hot.repo.record_run_creation(owner_id=hot.agent.home_paths.owner_id, run_id="child", role="assistant",
                                        parent_run_id="main", attempt_status=initial)
    hot.repo.publish_thread_stop([[hot.scope.thread_id, hot.record["agent_run_id"], hot.record["attempt_id"]]], "stop")
    for reuse in (True, False):
        with pytest.raises(RuntimeStopFenced):
            hot.repo.create_attempt(child["agent_run_id"], reuse_pending=reuse)
    assert hot.repo.current_attempt(child["agent_run_id"])["attempt_id"] == child["attempt_id"]
    assert hot.repo.current_attempt(child["agent_run_id"])["status"] == initial


def test_partially_readable_links_keep_confirmed_root(hot, monkeypatch):
    from agent_py_agent.agent.gateway_parts import control_service

    assert _publish(hot)
    scope = replace(hot.control_scope, metadata={"stop_scope": "thread", "target_thread_id": hot.scope.thread_id,
                                                "target_thread_ids": [hot.scope.thread_id]})
    snapshot = control_service._control_conversation_links_snapshot
    def partial(*args):
        links, _, execution = snapshot(*args)
        return links, [{"error_type": "damaged_link"}], execution
    monkeypatch.setattr(control_service, "_control_conversation_links_snapshot", partial)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, scope, prepare_fence=True)
    assert manifest["stop_attempts"] == [[hot.scope.thread_id, hot.record["agent_run_id"], hot.record["attempt_id"]]]
    assert manifest["complete"] is False and manifest["fence_errors"]["links_lookup"] == "incomplete_links"
    sealed = stop_convergence.publish_stop_manifest(hot.agent, hot.paths, scope, manifest, "partial")
    with pytest.raises(RuntimeStopFenced):
        hot.repo.create_tool_operation(agent_run_id=hot.record["agent_run_id"], attempt_id=hot.record["attempt_id"],
                                      operation_type="blocked")

    from agent_py_agent.agent.gateway_parts.control_operation_service import _stop_convergence_state
    from agent_py_agent.tests.test_gateway_unpromoted_stop import _stop as stop_live
    from agent_py_agent.tests.test_stop_authority_closure import _commit_terminal

    with stop_convergence.stop_targets_scope(sealed) as targets:
        assert stop_live(hot).ok
    sealed["acted"] = stop_convergence.acted_lists(targets)
    _commit_terminal(hot)
    proofs = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, scope, sealed)
    assert proofs["converged"] and _stop_convergence_state(sealed, proofs) == "physical_exit_unconfirmed"


@pytest.mark.parametrize("outlast_budget", [False, True], ids=["transient_busy", "budget_expired"])
def test_sqlite_busy_fence_recovers_on_original_stop_lane(gateway, monkeypatch, outlast_budget):
    from agent_py_agent.agent.concurrency.interrupt import (
        register_interrupt_wakeup,
        register_interruptible,
    )
    from agent_py_agent.agent.conversation.control_commands import (
        conversation_request_interrupt_name,
    )
    from agent_py_agent.agent.gateway_parts import control_operation_service, request_worker
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
    from agent_py_agent.agent.runtime_db.schema import RuntimeWriteFence

    if not outlast_budget:
        monkeypatch.setattr(stop_convergence, "STOP_FIRST_CONVERGENCE_WAIT_SECONDS", 1.0)
    agent, paths, _ = gateway
    thread = _thread(gateway)
    queued = _queued(gateway, thread, "message")
    path = paths.processing / queued.name
    queued.rename(path)
    write_json_file_atomic(path, {**read_json_file(path), "status": "processing", "turn_phase": "open",
                                  "execution_attempt_id": "transport"})
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id="task", run_id="main",
                                   thread_id=thread.thread_id, role="main")
    assert GatewayTaskBindingWriter(path, "message", execution_attempt_id="transport").bind_runtime_authority({
        "invocation_run_id": "message", "task_id": "task", "run_id": "main",
        "agent_run_id": run["agent_run_id"], "attempt_id": run["attempt_id"],
    })

    # 真实的人早就用过领取记录和插话的几张表；停止不是第一个用它们的，不会在这时候才搬。
    agent.conversation_store.claims.load_report(thread.thread_id)
    agent.conversation_store.guidance.recovery.reject_pending("earlier-turn")
    ready, cancel, exit_allowed = Event(), Event(), Event()
    begin, locked, attempted = Event(), Event(), Event()
    execute = RuntimeWriteFence.execute

    def observe_begin(conn, sql, parameters=()):
        if sql == "BEGIN IMMEDIATE" and str(conn._db_path) == str(repo.db_path) and not begin.is_set():
            begin.set()
            assert locked.wait(5)
            try:
                return execute(conn, sql, parameters)
            finally:
                attempted.set()
        return execute(conn, sql, parameters)

    monkeypatch.setattr(RuntimeWriteFence, "execute", observe_begin)

    def sqlite_writer():
        assert begin.wait(5)
        with closing(sqlite3.connect(repo.db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            locked.set()
            if outlast_budget:
                assert attempted.wait(5) and cancel.wait(5)
            else:
                assert not attempted.wait(0.05)
            conn.commit()

    def running_request():
        with register_interruptible(conversation_request_interrupt_name("message")), register_interrupt_wakeup(cancel):
            ready.set()
            assert cancel.wait(10) and exit_allowed.wait(10)
        request_worker._finish_claimed_gateway_request(
            paths, path, "message", {"id": "message", "status": "interrupted", "ok": False, "response": "已中断"},
            conversation_store=agent.conversation_store, execution_agent=agent,
        )

    def fence_row():
        with closing(sqlite3.connect(repo.db_path)) as conn:
            return conn.execute("SELECT stop_id FROM thread_stop_fences WHERE attempt_id=?", (run["attempt_id"],)).fetchone()

    with ThreadPoolExecutor(2) as workers:
        writer, runner = workers.submit(sqlite_writer), workers.submit(running_request)
        try:
            assert ready.wait(5)
            code, body = _stop(gateway, "stop-busy")
            writer.result(5)
            assert code == 202 and body["control_state"] == "stop_convergence_pending", body
            op = body["operation_id"]
            stored = read_json_file(_receipt_path(gateway, op))["stop_manifest"]
            assert cancel.is_set() and read_json_file(path)["cancel_requested"]
            assert stored["acted"]["requests"] == ["message"] and _obligations(gateway) == [op]
            if outlast_budget:
                receipt_path = _receipt_path(gateway, op)
                before = receipt_path.read_bytes()
                get_code, status = _request(gateway, "GET", f"/control-status/{op}")
                assert get_code == 200 and status["control_state"] == "stop_convergence_pending"
                with monkeypatch.context() as expired:
                    expired.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
                    get_code, status = _request(gateway, "GET", f"/control-status/{op}")
                    assert get_code == 200 and status["control_state"] == "physical_exit_unconfirmed"
                    assert any(item["id"] == "database_fence" for item in status["details"]["convergence"]["pending"])
                assert receipt_path.read_bytes() == before and _obligations(gateway) == [op]
                assert stored["frozen_at"] == 0 and fence_row() is None
                assert stored["fence_errors"]["database_publish"] == "SQLITE_BUSY"
                assert not stored["complete"] and stored["pending_database_fence"]["roots"] == stored["stop_attempts"]
            else:
                assert stored["frozen_at"] > 0 and stored["complete"] and "fence_errors" not in stored
                assert fence_row() == (op,)
                with pytest.raises(RuntimeStopFenced):
                    repo.create_tool_operation(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"],
                                               operation_type="after-freeze")
        finally:
            exit_allowed.set()
        runner.result(5)

    later = _queued(gateway, thread, "later")
    control_operation_service.drain_stop_obligations(agent, paths)
    code, result = _request(gateway, "GET", f"/control-status/{op}")
    assert code == 200 and result["control_state"] == "completed", result
    assert all(result["details"]["convergence"]["proofs"].values()) and not _obligations(gateway)
    sealed = read_json_file(_receipt_path(gateway, op))["stop_manifest"]
    assert sealed["candidates"] == stored["candidates"] and not read_json_file(later).get("cancel_requested")
    assert sealed["frozen_at"] > 0 and sealed["complete"] and "fence_errors" not in sealed
    assert "pending_database_fence" not in sealed and fence_row() == (op,)
    with pytest.raises(RuntimeStopFenced):
        repo.create_tool_operation(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"],
                                   operation_type="after-convergence")
