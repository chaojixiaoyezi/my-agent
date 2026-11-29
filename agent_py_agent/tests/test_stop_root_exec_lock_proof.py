"""退出证明读取实际 RuntimeDB 执行锁，并保留读错时的未知项。"""
import pytest

from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.control_operation_service import _stop_convergence_state
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot


@pytest.mark.parametrize("lookup_by_run", [False, True])
def test_root_requires_original_exec_lock_to_be_released(hot, lookup_by_run):
    task_id = "main" if lookup_by_run else "task"
    hot.agent.conversation_store.tasks.bind({
        "task_id": task_id, "thread_id": hot.scope.thread_id, "status": "interrupted",
    })
    run_id = hot.record["agent_run_id"]
    attempt = hot.repo.create_attempt(run_id)
    assert hot.repo.has_active_exec_lock(run_id)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    manifest["acted"] = {kind: [task_id] if kind == "roots" else [] for kind in stop_convergence.STOP_TARGET_KINDS}

    blocked = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert blocked["pending"] == [{
        "kind": "root",
        "id": task_id,
        "missing": ["physical_exit", "capacity_released"],
        "reasons": ["runtime_execution_lock_active"],
    }]
    assert _stop_convergence_state(manifest, blocked) == "stop_convergence_pending"
    assert hot.repo.settle_agent_run(agent_run_id=run_id, attempt_id=attempt["attempt_id"], status="cancelled")["settled"]
    assert not hot.repo.has_active_exec_lock(run_id)
    released = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert _stop_convergence_state(manifest, released) == "completed"


def test_exec_lock_read_error_is_unproven_and_unmanaged_mode_skips(hot, monkeypatch):
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    manifest["acted"] = {kind: ["task"] if kind == "roots" else [] for kind in stop_convergence.STOP_TARGET_KINDS}

    def unavailable(_run_id):
        raise OSError("synthetic lock read error")

    monkeypatch.setattr(hot.repo, "has_active_exec_lock", unavailable)
    result = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert result["proofs"] == dict.fromkeys(stop_convergence.STOP_PROOF_NAMES, False)
    monkeypatch.setattr(hot.agent.subagents, "runtime_db", None)
    result = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert result["converged"]
