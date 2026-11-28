"""根已终态时，停止回执仍须等待本树原执行轮的宿主退场。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)
from agent_py_agent.agent.common import capacity_profile, subprocess_admission
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.control_operation_service import _stop_convergence_state
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot


def _bind_root(hot, root="task"):
    hot.agent.conversation_store.tasks.bind({"task_id": root, "thread_id": hot.scope.thread_id, "status": "active"})


def _settle_root(hot):
    hot.agent.conversation_store.tasks.update_status({"task_id": "task", "status": "interrupted"})
    assert hot.repo.settle_agent_run(agent_run_id=hot.record["agent_run_id"],
                                     attempt_id=hot.record["attempt_id"], status="cancelled")["settled"]


@pytest.mark.parametrize(("depth", "end_state", "late_session"), [
    (1, "completed", False), (2, "failed", False), (1, "completed", True),
])
def test_terminal_root_waits_for_exact_descendant_session(hot, depth, end_state, late_session, monkeypatch):
    manager = hot.agent.subagents
    _bind_root(hot)
    parent = "task"
    for level in range(1, depth + 1):
        child = manager.create_run(goal="原工作树", parent_id=parent, root_id="task", depth=level, role="worker")
        parent = child.id
    neighbor = manager.create_run(goal="另一棵树", parent_id="other", root_id="other", depth=1, role="worker")
    neighbor_attempt = manager.lifecycle.prepare_runner_attempt(neighbor.id).runner_active_attempt_id
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    gate = subprocess_admission.SubprocessAdmissionGate(capacity=2)
    monkeypatch.setattr(subprocess_admission, "_runner_gate", gate)
    with capacity_profile.gateway_hosted_scope():
        slot = gate.acquire("original", kind="runner", timeout_seconds=2)
    gate.bind_runner_attempt(slot, child.id, attempt)
    admit, started, release = Event(), Event(), Event()
    if not late_session:
        admit.set()

    def run_child():
        try:
            assert admit.wait(10)
            with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)):
                started.set()
                assert release.wait(20)
                if end_state == "failed":
                    raise InterruptedError("原执行轮退出")
        finally:
            gate.release(slot, exit_confirmed=False)

    def proof():
        return stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)

    with runner_session_lease(RunnerSessionPoolLease(manager, neighbor.id, attempt_id=neighbor_attempt)):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_child)
            try:
                if not late_session:
                    assert started.wait(10)
                manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
                assert manifest["complete"]
                if late_session:
                    assert ["task", child.id, attempt, ""] in manifest["runner_refs"]
                    admit.set()
                    assert started.wait(10)
                manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
                stop_convergence.validate_stop_manifest(manifest)
                assert not hot.agent.prepare_request_subagent_stop("task", reason="conversation_user_stop").unconfirmed
                _settle_root(hot)
                stopped = manager.load(child.id)
                assert stopped.status == "CANCELLED"
                assert stopped.attributes["cancel_subagents"]["stop_receipt"]["runner_session_ids"] == [
                    stopped.attributes["runner_session"]["session_id"],
                ]
                live = proof()
                assert live["pending"] == [{
                    "kind": "runner", "id": child.id, "missing": ["physical_exit", "capacity_released"],
                }]
                assert not live["proofs"]["physical_exit"] and not live["proofs"]["capacity_released"]
                assert _stop_convergence_state(manifest, live) == "stop_convergence_pending"
            finally:
                admit.set()
                release.set()
            if end_state == "failed":
                with pytest.raises(InterruptedError, match="原执行轮退出"):
                    future.result(timeout=10)
            else:
                future.result(timeout=10)
        assert manager.load(child.id).attributes["runner_session"]["status"] == end_state
        assert manager.load(neighbor.id).attributes["runner_session"]["status"] == "running"
        retained = proof()
        assert not retained["proofs"]["physical_exit"] and not retained["proofs"]["capacity_released"]
        with capacity_profile.gateway_hosted_scope():
            other_slot = gate.acquire("neighbor", kind="runner", timeout_seconds=2)
        try:
            gate.bind_runner_attempt(other_slot, neighbor.id, neighbor_attempt)
            gate.confirm_late_exit(slot)
            assert gate.attempt_occupies_slot(neighbor.id, neighbor_attempt)
            assert _stop_convergence_state(manifest, proof()) == "completed"
        finally:
            gate.release(other_slot)

        # 原会话的宿主证明丢失时，另一个已结束会话不能替它签字。
        load = manager.load

        def read_replacement(run_id):
            task = load(run_id)
            if run_id == child.id:
                original = task.attributes["runner_session"]
                task.attributes = {**task.attributes, "runner_session": {**original, **replacement}}
            return task

        with monkeypatch.context() as changed:
            changed.setattr(manager, "load", read_replacement)
            for replacement in ({"session_id": "later-session"}, {"attempt_id": "later-attempt"}, {"ended_at": None}):
                unconfirmed = proof()["proofs"]
                assert not unconfirmed["physical_exit"] and not unconfirmed["capacity_released"]


def test_legacy_root_receipt_without_frozen_runner_identities_remains_unconfirmed(hot):
    _bind_root(hot)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    manifest.pop("runner_refs", None)
    manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
    _settle_root(hot)
    stop_convergence.validate_stop_manifest(manifest)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert not proof["proofs"]["physical_exit"] and not proof["proofs"]["capacity_released"]
    assert any(row["kind"] == "manifest" for row in proof["pending"])


@pytest.mark.parametrize("legacy", [True, False])
def test_idle_stop_with_no_acted_targets_can_complete(hot, legacy):
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    manifest["acted"] = {kind: [] for kind in stop_convergence.STOP_TARGET_KINDS}
    if legacy:
        manifest.pop("runner_refs", None)
    stop_convergence.validate_stop_manifest(manifest)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert all(proof["proofs"].values()) and not proof["pending"]
    assert _stop_convergence_state(manifest, proof) == "completed"


def test_all_roots_share_one_bounded_canonical_runner_read_budget(hot, monkeypatch):
    monkeypatch.setattr(stop_convergence, "_STOP_MANIFEST_TARGET_LIMIT_RECORDS", 2)
    manager = hot.agent.subagents
    children = {}
    for root, size in (("root-a", 1), ("root-b", 2)):
        _bind_root(hot, root)
        children[root] = {
            manager.create_run(goal=f"子代理 {i}", parent_id=root, root_id=root, depth=1, role="worker").id
            for i in range(size)
        }
    reads = []
    load_rows = manager.list_runs_by_ids_report

    def observed_rows(ids):
        reads.extend(ids)
        return load_rows(ids)

    monkeypatch.setattr(manager, "list_runs_by_ids_report", observed_rows)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] is False
    assert len(reads) <= 2 and set(reads) == children["root-a"]
    manifest["acted"] = {"requests": [], "roots": sorted(children), "turns": [], "processes": []}
    stop_convergence.validate_stop_manifest(manifest)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert not proof["proofs"]["physical_exit"] and not proof["proofs"]["capacity_released"]


@pytest.mark.parametrize("broken_history", [False, True])
def test_prepared_runner_distinguishes_no_session_from_unknown_history(hot, broken_history):
    manager = hot.agent.subagents
    _bind_root(hot)
    child = manager.create_run(goal="等待派工", parent_id="task", root_id="task", depth=1, role="worker")
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] and ["task", child.id, attempt, ""] in manifest["runner_refs"]
    if broken_history:
        def break_history(current):
            current.attributes = {**current.attributes, "runner_session_history": [{"session_id": "incomplete"}]}
        manager.mutate(child.id, break_history)
    manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
    assert not hot.agent.prepare_request_subagent_stop("task", reason="conversation_user_stop").unconfirmed
    _settle_root(hot)
    receipt = manager.load(child.id).attributes["cancel_subagents"]["stop_receipt"]
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    if broken_history:
        assert "runner_session_ids" not in receipt
        assert not proof["proofs"]["physical_exit"] and not proof["proofs"]["capacity_released"]
    else:
        assert receipt["runner_session_ids"] == []
        assert _stop_convergence_state(manifest, proof) == "completed"
