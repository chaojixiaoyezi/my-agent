"""真实 claim/RuntimeDB 与停止回执的交错验证。"""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Event

import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_authority
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.concurrency.interrupt import (
    register_interrupt_callback,
    register_interruptible,
)
from agent_py_agent.agent.conversation import task_resources
from agent_py_agent.agent.conversation.background_execution import _BackgroundRunControl
from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    bind_claim_execution,
    publish_claim_runtime_authority,
)
from agent_py_agent.agent.conversation.control_commands import session_task_interrupt_name
from agent_py_agent.agent.conversation.run_claim import conversation_claim_interrupt_name
from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest, _run_params
from agent_py_agent.agent.conversation.session_task_dispatch import (
    SessionTaskDispatchPlan,
    dispatch_session_task,
)
from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate
from agent_py_agent.agent.conversation.task_promotion import promote_conversation_task_for_run
from agent_py_agent.agent.gateway_parts import control_service, stop_convergence
from agent_py_agent.agent.gateway_parts.execution_target import read_gateway_execution_target
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot
from agent_py_agent.tests.test_stop_authority_closure import _freeze_linked_stop, _stop
from agent_py_agent.tests.test_stop_convergence_state_machine import _request, _thread
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


@pytest.mark.parametrize("route", ["/control", "/client/turn-stop"])
def test_promoted_original_blank_claim_remains_unproven_while_body_is_held(gateway, monkeypatch, route):
    import json

    agent, paths, _server = gateway
    store = agent.conversation_store
    thread = _thread(gateway)
    source = store.threads.get_or_create({
        "channel": "feishu", "channel_conversation_id": "c-source", "channel_user_id": "u-1",
        "canonical_user_id": "u-1", "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    outcome = dispatch_session_task(agent, SessionTaskDispatchPlan(source.thread_id, thread.thread_id, "原派活"),
                                    thread, CapabilityConfig())
    assert outcome.ok, outcome.output
    task = store.session_tasks.load(json.loads(outcome.output)["task_id"])
    params = _run_params(thread.thread_id, BackgroundRunRequest(thread_id=thread.thread_id,
        reason="session_task", host_session_task_id=task.task_id), agent, thread=thread)
    turn_id = params.request_id
    store.session_tasks.advance(task.task_id, SessionTaskUpdate("accepted", conversation_request_id=turn_id))
    claim = store.claims.acquire({"thread_id": thread.thread_id, "task_id": "", "reason": "session_task"})
    assert claim and claim["task_id"] == ""
    control = _BackgroundRunControl(turn_id, params.conversation_task_binding_callback,
                                    workspace_ref=params.workspace_ref)
    monkeypatch.setattr(agent, "_current_run_params", _bind_main_agent_authority(
        agent, replace(params, conversation_task_binding_callback=control)), raising=False)
    root = promote_conversation_task_for_run(agent, agent._current_run_params)
    assert root.task_id == task.task_id
    with bind_claim_execution(ClaimExecutionBinding(store.claims, thread.thread_id, claim["claim_id"], thread.thread_id)):
        authority = control.runtime_authority()
        publish_claim_runtime_authority({"invocation_run_id": turn_id, **authority})
    control.finish()
    assert store.claims.load(thread.thread_id)["task_id"] == ""
    ready, cancelled, release = Event(), Event(), Event()
    finalizing, finish, cleanup_done = Event(), Event(), Event()
    cleanup = control_service.run_tracked_cleanup

    def observe_cleanup(target_id, run):
        try:
            return cleanup(target_id, run)
        finally:
            if target_id == task.task_id:
                cleanup_done.set()

    monkeypatch.setattr(control_service, "run_tracked_cleanup", observe_cleanup)

    def body():
        try:
            with (register_interruptible(session_task_interrupt_name(turn_id)),
                  register_interruptible(conversation_claim_interrupt_name(claim["claim_id"])),
                  register_interrupt_callback(cancelled.set)):
                ready.set()
                assert release.wait(15)
        finally:
            finalizing.set()
            assert finish.wait(15)
            store.claims.finish({"thread_id": thread.thread_id, "claim_id": claim["claim_id"], "status": "cancelled"})

    payload = {"message_id": "stop-held-body"} if route == "/client/turn-stop" else {
        "command": "/stop", "metadata": {"message_id": "stop-held-body"},
    }

    def proofs(receipt):
        return (receipt.get("convergence") or receipt["details"]["convergence"])["proofs"]

    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(body)
        try:
            assert ready.wait(5)
            target = read_gateway_execution_target(paths, store, thread.thread_id)
            status, receipt = _request(gateway, "POST", route, payload)
            observed = proofs(receipt)
            print("held-body", status, receipt.get("control_state"), observed, "interrupt_delivered", cancelled.is_set())
            assert target is not None and target.claim_id == claim["claim_id"]
            assert cancelled.is_set() and worker.running()
            assert receipt["control_state"] == "stop_convergence_pending"
            assert not observed["physical_exit"] and not observed["capacity_released"]
            release.set()
            assert finalizing.wait(5) and cleanup_done.wait(5)
            _, still_held = _request(gateway, "POST", route, payload)
            assert still_held["control_state"] == "stop_convergence_pending"
            assert not proofs(still_held)["physical_exit"] and not proofs(still_held)["capacity_released"]
        finally:
            release.set()
            finish.set()
            worker.result(timeout=10)

    successor = store.claims.acquire({"thread_id": thread.thread_id, "task_id": "", "reason": "session_task"})
    assert successor and successor["claim_id"] != claim["claim_id"]
    repo = agent.subagents.runtime_db
    next_attempt = repo.create_attempt(authority["agent_run_id"])
    assert repo.has_active_exec_lock(authority["agent_run_id"])
    successor_cancelled = Event()
    try:
        with (register_interruptible(conversation_claim_interrupt_name(successor["claim_id"])),
              register_interrupt_callback(successor_cancelled.set)):
            status, final = _request(gateway, "POST", route, payload)
        assert status == 200 and final["control_state"] == "completed"
        assert all(proofs(final).values()) and not successor_cancelled.is_set()
        assert store.claims.load(thread.thread_id)["claim_id"] == successor["claim_id"]
        assert repo.get_attempt(next_attempt["attempt_id"])["status"] == "running"
    finally:
        store.claims.finish({"thread_id": thread.thread_id, "claim_id": successor["claim_id"], "status": "finished"})
        repo.settle_agent_run(agent_run_id=authority["agent_run_id"], attempt_id=next_attempt["attempt_id"],
                              status="cancelled")


def test_real_primary_sqlite_busy_still_delivers_and_freezes(hot, monkeypatch):
    run_id = hot.record["agent_run_id"]
    attempt = hot.repo.create_attempt(run_id)
    attempt_id = attempt["attempt_id"]
    assert attempt["status"] == "running" and hot.repo.has_active_exec_lock(run_id)
    child = hot.agent.subagents.create_run(goal="待取消", parent_id="task", root_id="task", depth=1, role="worker")
    # 正式 writer 发表当前执行轮，再用同一停止路径冻结原任务及请求。
    assert hot.writer.bind_runtime_authority({
        "invocation_run_id": "message", "task_id": "task", "run_id": "main",
        "agent_run_id": run_id, "attempt_id": attempt_id,
    })
    linked_stop = _freeze_linked_stop(hot)
    close = task_resources.close_main_task_authority
    connect = hot.repo._runtime_connect
    sqlite_codes = []

    def quick_connect():
        conn = connect()
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    def close_under_real_write_lock(*args, **kwargs):
        with closing(sqlite3.connect(hot.repo.db_path)) as held, monkeypatch.context() as patch:
            held.execute("BEGIN IMMEDIATE")
            patch.setattr(hot.repo, "_runtime_connect", quick_connect)
            try:
                return close(*args, **kwargs)
            except sqlite3.Error as error:
                sqlite_codes.append(error.sqlite_errorcode)
                raise
            finally:
                held.rollback()

    monkeypatch.setattr(task_resources, "close_main_task_authority", close_under_real_write_lock)
    cancelled = Event()
    with register_interruptible("conversation-request:task"), register_interrupt_callback(cancelled.set):
        result, manifest = _stop(hot, linked_stop)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    status = hot.agent.subagents.load(child.id).status
    print("busy", sqlite_codes, result.error_code, manifest["acted"], status, proof["proofs"])
    assert sqlite_codes == [sqlite3.SQLITE_BUSY]
    assert result.error_code == "TASK_RESOURCE_STOP_UNCONFIRMED"
    assert cancelled.is_set()
    assert status == "CANCELLED"
    assert manifest["acted"]["roots"] == ["task"] and manifest["acted_partial"]
    assert hot.agent.conversation_store.tasks.load("task").status == "interrupted"
    assert hot.repo.get_attempt(attempt_id)["status"] == "running"
    assert not proof["proofs"]["physical_exit"] and not proof["proofs"]["capacity_released"]
