"""停止写 executing 失败后，原冻结的后台 claim 和受管进程仍可收到第一次取消。"""
import errno
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from agent_py_agent.agent.concurrency.interrupt import (
    register_interrupt_wakeup,
    register_interruptible,
)
from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    bind_claim_execution,
    publish_claim_runtime_authority,
)
from agent_py_agent.agent.conversation.run_claim import conversation_claim_interrupt_name
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.tooling.background_process_launch import start_background_process
from agent_py_agent.agent.tooling.process_registry import process_registry
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    ProcessSessionTransaction,
    process_session_store_root,
)
from agent_py_agent.tests._managed_process_harness import managed_request
from agent_py_agent.tests.test_gateway_conversation_control import _bind_durable_task
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _receipt_path,
    _request,
    _stop,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def _failed_stop(gateway, monkeypatch, *, window="before_executing", expired=True):
    write = operations._stop_receipt_write
    failed = []

    def fail_once(paths, receipt):
        if window == "before_fence":
            reached = receipt.state == "prepared" and receipt.stop_manifest
            if reached:
                write(paths, receipt)
        elif window == "before_executing":
            reached = receipt.state == "executing"
        else:
            reached = receipt.state in {"completed", "stop_convergence_pending", "physical_exit_unconfirmed"}
        if reached and not failed:
            failed.append(receipt.operation_id)
            raise OSError(errno.EIO, "停止回执写入中断")
        write(paths, receipt)

    with monkeypatch.context() as fault:
        fault.setattr(operations, "_stop_receipt_write", fail_once)
        assert _stop(gateway, "stop-background")[0] == 500
    op, = failed
    if expired:
        monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0)
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    path = _receipt_path(gateway, op)
    before = path.read_bytes()
    assert _request(gateway, "GET", f"/control-status/{op}")[0] == 200
    assert path.read_bytes() == before
    return path


def _bind_claim(agent, thread, link, turn):
    store = agent.conversation_store
    run = agent.subagents.runtime_db.record_run_creation(owner_id=agent.home_paths.owner_id,
        conversation_task_id=link.task_id, thread_id=thread.thread_id, run_id=turn, role="main")
    claim = store.claims.acquire({"thread_id": thread.thread_id, "task_id": link.task_id,
                                 "reason": "thread_goal_continue"})
    with bind_claim_execution(ClaimExecutionBinding(store.claims, thread.thread_id, claim["claim_id"], thread.thread_id)):
        publish_claim_runtime_authority({"invocation_run_id": turn, "run_id": turn, "task_id": link.task_id,
                                         "agent_run_id": run["agent_run_id"], "attempt_id": run["attempt_id"]})
    return claim["claim_id"], run


@contextmanager
def _live_claim(claim_id):
    started, cancelled, release = Event(), Event(), Event()

    def run():
        with register_interruptible(conversation_claim_interrupt_name(claim_id)), register_interrupt_wakeup(cancelled):
            started.set()
            assert release.wait(30)

    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(run)
        try:
            assert started.wait(5)
            yield cancelled
        finally:
            release.set()
            future.result(5)


@pytest.mark.parametrize("generation", ["original", "successor", "unidentifiable"])
def test_overdue_delivery_binds_background_claim_and_runtime_attempt(gateway, monkeypatch, generation):
    agent, paths, _ = gateway
    store = agent.conversation_store
    thread, link = _bind_durable_task(agent, "task")
    claim, run = _bind_claim(agent, thread, link, "original-turn")
    with _live_claim(claim) as cancelled:
        path = _failed_stop(gateway, monkeypatch)
        prepared = read_json_file(path)
        manifest = prepared["stop_manifest"]
        assert manifest["stop_requests"] == []
        assert manifest["turn_claims"] == {"original-turn": [claim, link.task_id, run["agent_run_id"], run["attempt_id"]]}
        assert manifest["stop_attempts"] == [[thread.thread_id, run["agent_run_id"], run["attempt_id"]]]
        assert not cancelled.is_set()
        if generation == "original":
            operations.drain_stop_obligations(agent, paths)
            assert cancelled.is_set()
            assert store.tasks.load(link.task_id).status == "interrupted"
            assert read_json_file(path)["stop_manifest"]["acted"]["turns"] == ["original-turn"]
            return
        if generation == "unidentifiable":
            manifest.pop("turn_claims")
            manifest["stop_attempts"] = []
            write_json_file_atomic(path, prepared)
            operations.drain_stop_obligations(agent, paths)
            assert not cancelled.is_set()
        else:
            store.claims.finish({"thread_id": thread.thread_id, "claim_id": claim, "status": "finished"})
            newer_claim, newer_run = _bind_claim(agent, thread, link, "successor-turn")
            with _live_claim(newer_claim) as successor_cancelled:
                operations.drain_stop_obligations(agent, paths)
                assert not successor_cancelled.is_set()
            op = agent.subagents.runtime_db.create_tool_operation(agent_run_id=newer_run["agent_run_id"],
                attempt_id=newer_run["attempt_id"], operation_type="next-generation")
            assert op["status"] == "CLAIMED"
        assert store.tasks.load(link.task_id).status == "active"
        result = read_json_file(path)
        assert result["state"] == "physical_exit_unconfirmed"
        assert not all(result["result"]["details"]["convergence"]["proofs"].values())


@pytest.mark.parametrize(("replaced", "expired", "entry"), [
    (False, True, "lane"), (True, True, "lane"), (True, False, "lane"), (True, False, "repeated_post"),
])
def test_root_without_claim_requires_the_frozen_runtime_attempt(gateway, monkeypatch, replaced, expired, entry):
    agent, paths, _ = gateway
    thread, link = _bind_durable_task(agent, "durable-root")
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=link.task_id,
                                   thread_id=thread.thread_id, run_id="root-run", role="main")
    path = _failed_stop(gateway, monkeypatch, window="before_fence", expired=expired)
    manifest = read_json_file(path)["stop_manifest"]
    assert not manifest.get("turn_claims") and not manifest["stop_requests"]
    assert manifest["stop_attempts"] == [[thread.thread_id, run["agent_run_id"], run["attempt_id"]]]
    if replaced:
        assert repo.settle_agent_attempt(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"])["settled"]
        newer = repo.create_attempt(run["agent_run_id"])
        assert newer["attempt_id"] != run["attempt_id"]
    if entry == "lane":
        operations.drain_stop_obligations(agent, paths)
    else:
        code, response = _stop(gateway, "stop-background")
        assert code in {200, 202} and response["operation_id"] == path.stem
    receipt = read_json_file(path)
    if replaced:
        assert agent.conversation_store.tasks.load(link.task_id).status == "active"
        expected = "physical_exit_unconfirmed" if expired else "stop_convergence_pending"
        assert receipt["state"] == expected
        assert not all(receipt["result"]["details"]["convergence"]["proofs"].values())
        assert repo.create_tool_operation(agent_run_id=run["agent_run_id"], attempt_id=newer["attempt_id"],
                                          operation_type="successor-work")["status"] == "CLAIMED"
    else:
        assert agent.conversation_store.tasks.load(link.task_id).status == "interrupted"
        assert repo.get_attempt(run["attempt_id"])["status"] == "cancelled"
        assert receipt["stop_manifest"]["acted"]["roots"] == [link.task_id]


@contextmanager
def _live_process(agent, thread_id, directory):
    owner = str(agent.home_paths.owner_home_dir)
    access = ProcessAccessScope(agent.home_paths.owner_id, thread_id, owner)
    scope = ProcessExecutionScope(owner, thread_id, "finished-task", "original-run", "attempt")
    root = process_session_store_root(owner, owner)
    request = managed_request(directory, access_scope=access, execution_scope=scope, store_root=root)
    hosted = start_background_process(request, startup_timeout_seconds=8)
    try:
        handle = process_registry.attach(hosted.record, hosted.process, hosted.store_root)
        yield handle.session_id, hosted.process, ProcessSessionStore(root)
    finally:
        if hosted.process.poll() is None:
            process_registry.kill(str(hosted.record["session_id"]), access, root)
        hosted.process.wait(10)


@pytest.mark.parametrize("after_delivery", [False, True])
def test_overdue_stop_reclaims_only_original_managed_process(gateway, monkeypatch, tmp_path, after_delivery):
    agent, paths, _ = gateway
    thread = _thread(gateway)
    agent.conversation_store.tasks.bind({"thread_id": thread.thread_id, "task_id": "finished-task",
                                          "goal": "已结束的后台轮", "status": "cancelled"})
    with _live_process(agent, thread.thread_id, tmp_path / "first") as (original, old, store):
        path = _failed_stop(gateway, monkeypatch, window="after_delivery" if after_delivery else "before_executing")
        manifest = read_json_file(path)["stop_manifest"]
        assert manifest and manifest["candidates"]["processes"] == [original]
        assert store.load(original).record["stop_requested"] is after_delivery
        deliveries = []
        request_stop = ProcessSessionTransaction.request_stop_with_coverage

        def observe_delivery(transaction, *args, **kwargs):
            selection = request_stop(transaction, *args, **kwargs)
            deliveries.append([record["session_id"] for record in selection.receipt.records])
            return selection

        monkeypatch.setattr(ProcessSessionTransaction, "request_stop_with_coverage", observe_delivery)
        with _live_process(agent, thread.thread_id, tmp_path / "second") as (successor, new, _):
            operations.drain_stop_obligations(agent, paths)
            assert store.load(original).record["stop_requested"]
            old.wait(10)
            expected = [] if after_delivery else [[original]]
            assert deliveries == expected
            assert read_json_file(path)["stop_manifest"]["acted"]["processes"] == [original]
            assert new.poll() is None and not store.load(successor).record["stop_requested"]
            operations.drain_stop_obligations(agent, paths)
            assert deliveries == expected
            assert new.poll() is None and not store.load(successor).record["stop_requested"]
