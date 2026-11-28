"""无原身份的停止目标保留未证结论并停止调度，历史回执按原期限清理。"""
import sqlite3
from contextlib import ExitStack

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.tests.test_r4_stop_overdue_frozen_targets import (
    _bind_claim,
    _bind_durable_task,
    _failed_stop,
    _live_claim,
    _live_process,
)
from agent_py_agent.tests.test_r4_stop_undeliverable import _retention_after_deadline
from agent_py_agent.tests.test_s1_stop_obligation_self_heal import _Clock
from agent_py_agent.tests.test_stop_convergence_state_machine import _receipt_path, _request
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


@pytest.mark.parametrize("target_kind", ["turn", "root"])
def test_past_window_missing_frozen_identity_never_proves_or_retains_running_target(gateway, monkeypatch, target_kind):
    agent, _, _ = gateway
    thread, link = _bind_durable_task(agent, "original-root")
    with ExitStack() as stack:
        if target_kind == "turn":
            target = "original-turn"
            claim, _ = _bind_claim(agent, thread, link, target)
            interrupted = stack.enter_context(_live_claim(claim))
        else:
            target = link.task_id
            agent.subagents.runtime_db.record_run_creation(
                owner_id=agent.home_paths.owner_id, conversation_task_id=target,
                thread_id=thread.thread_id, run_id="original-run", role="main",
            )
        path = _failed_stop(gateway, monkeypatch, window="before_fence", expired=False)
        data = read_json_file(path)
        manifest = data["stop_manifest"]
        if target_kind == "turn":
            assert target in manifest.pop("turn_claims")
        else:
            assert target in manifest["stop_roots"]
        assert manifest["stop_attempts"]
        manifest["stop_attempts"] = []
        write_json_file_atomic(path, data)
        clock = _Clock()
        clock.now = manifest["stop_started_at"] + manifest["late_proof_window_seconds"] + 1
        monkeypatch.setattr(operations, "time", clock)
        monkeypatch.setattr(stop_convergence, "time", clock)
        final = _retention_after_deadline(gateway, data["operation_id"])
        missing = final["result"]["details"]["convergence"]
        assert final["stop_manifest"]["fence_errors"][target_kind + "_delivery"] == "original_identity_unavailable"
        assert not any(missing["proofs"].values())
        assert {"kind": target_kind, "id": target, "missing": list(stop_convergence.STOP_PROOF_NAMES)} in missing["pending"]
        assert agent.conversation_store.tasks.load(link.task_id).status == "active"
        if target_kind == "turn":
            assert not interrupted.is_set()


def test_busy_frozen_root_keeps_its_window_and_independent_process_exits(gateway, monkeypatch, tmp_path, caplog):
    agent, paths, _ = gateway
    thread, link = _bind_durable_task(agent, "busy-root")
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=link.task_id,
                                   thread_id=thread.thread_id, run_id="busy-root-run", role="main")
    agent.conversation_store.tasks.bind({"thread_id": thread.thread_id, "task_id": "finished-task",
                                        "goal": "已结清的独立进程任务", "status": "cancelled"})
    with _live_process(agent, thread.thread_id, tmp_path / "sibling") as (sid, process, store):
        interrupted = []
        write = operations._stop_receipt_write

        def before_delivery(paths, receipt):
            if receipt.state == "executing" and not interrupted:
                interrupted.append(receipt.operation_id)
                raise OSError("stop receipt before delivery")
            return write(paths, receipt)

        with monkeypatch.context() as preparation:
            preparation.setattr(operations, "_stop_receipt_write", before_delivery)
            assert _request(gateway, "POST", "/client/turn-stop", {"scope": "session", "message_id": "both"})[0] == 500
        path = _receipt_path(gateway, interrupted[0])
        monkeypatch.setattr(stop_convergence, "_INDEXES", {})
        monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0)
        initial = read_json_file(path)["stop_manifest"]
        assert initial["stop_roots"] == [link.task_id] and initial["stop_processes"] == [sid]
        assert initial["stop_attempts"] == [[thread.thread_id, run["agent_run_id"], run["attempt_id"]]]
        original = type(repo).main_agent_run_for_task

        def busy_one_root(repository, task_id):
            if task_id == link.task_id:
                exc = sqlite3.OperationalError("root read busy")
                exc.sqlite_errorcode, exc.sqlite_errorname = sqlite3.SQLITE_BUSY, "SQLITE_BUSY"
                raise exc
            return original(repository, task_id)

        with monkeypatch.context() as outage, caplog.at_level("DEBUG", logger=stop_convergence.__name__):
            outage.setattr(type(repo), "main_agent_run_for_task", busy_one_root)
            operations.drain_stop_obligations(agent, paths)
            process.wait(10)
            partial = read_json_file(path)["stop_manifest"]
            assert store.load(sid).record["stop_requested"] and partial["acted"]["processes"] == [sid]
            assert not partial["acted"]["roots"] and partial["pending_first_delivery"]
            assert "root_delivery" not in partial.get("fence_errors", {})
            assert "GATEWAY_STOP_ROOT_PROOF_UNAVAILABLE SQLITE_BUSY" in caplog.text
            assert agent.conversation_store.tasks.load(link.task_id).status == "active"
        monkeypatch.setattr(stop_convergence, "_INDEXES", {})
        operations.drain_stop_obligations(agent, paths)
        assert read_json_file(path)["stop_manifest"]["acted"]["roots"] == [link.task_id]
        assert repo.get_attempt(run["attempt_id"])["status"] == "cancelled"
