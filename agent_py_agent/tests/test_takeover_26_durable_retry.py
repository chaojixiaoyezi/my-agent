"""验证精确认领下的供应商退避回队、物理工位归还和跨重启期限。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.errors import ProviderTransientError
from agent_py_agent.agent.gateway_parts import recovery, request_binding, request_execution
from agent_py_agent.agent.gateway_parts import request_worker as rw
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests.test_gateway_durable_dispatch_scope import context as context
from agent_py_agent.tests.test_opus60_0b_admission import (
    _ask,
    _enqueue,
)
from agent_py_agent.tests.test_opus60_0b_admission import (
    admission as admission,
)
from agent_py_agent.tests.test_opus60_0b_admission import (
    clock as clock,
)
from agent_py_agent.tests.test_opus60_0b_admission import (
    gateway as gateway,
)


def _immediate_result(result):
    # 两个执行入口共享生成器协议，注入的终态无需等待模型。
    yield from ()
    return result


def test_real_executor_returns_slot_and_preserves_original_pin(admission, clock, gateway, monkeypatch, tmp_path):
    paths = gateway.paths
    gateway.agent.config.provider_transient_turn_resume_max_count = 2
    fake_time = SimpleNamespace(time=clock.time, monotonic=time.monotonic, sleep=time.sleep)
    monkeypatch.setattr(recovery, "time", fake_time)
    monkeypatch.setattr(request_execution, "time", fake_time)
    monkeypatch.setattr(gateway_loops, "admission", admission)
    attempts = []
    first_failed_at = clock.now
    due = first_failed_at + 90
    deadline = first_failed_at + 360

    def run(context):
        with request_binding.gateway_conversation_execution_lane(context, gateway.thread_id) as lane:
            attempts.append((context.request_id, lane["claim_id"], context.request["lease_epoch"]))
            error = ProviderTransientError("合成供应商暂时不可用")
            error.error_code = "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"
            error.provider_first_failed_at = first_failed_at
            error.provider_retry_not_before_at = due
            error.provider_retry_deadline_at = deadline
            raise error

    def run_steps(context, *, park=True):
        return (yield from _immediate_result(run(context)))

    monkeypatch.setattr(request_execution, "_run_gateway_ask_steps", run_steps)
    dispatcher = gateway_loops._RequestDispatcher(
        GatewayRunContext(gateway.agent, paths, tmp_path / "synthetic.yaml"), paths,
    )

    def dispatch():
        return rw.dispatch_pending_requests(paths, rw.AdmissionLimits(1, 1), dispatcher._submit)

    def finish_worker():
        with dispatcher._future_gate:
            futures = tuple(dispatcher._request_futures)
            dispatcher._request_futures.clear()
        assert len(futures) == 1
        futures[0].result(timeout=10)
        assert admission.snapshot()["total"] == 0

    try:
        original = _enqueue(paths, _ask("A", clock.now))
        assert dispatch() == 1
        finish_worker()
        parked = read_json_file(original)
        assert parked["not_before_at"] == due
        assert parked["active_turn_recovery"]["provider_first_failed_at"] == first_failed_at
        assert parked["active_turn_recovery"]["provider_retry_deadline_at"] == deadline
        assert parked["conversation_claim"]["task_id"] == "gateway:A"
        assert gateway.store.claims.load(gateway.thread_id)["claim_id"] == attempts[0][1]
        assert {pin.request_id for pin in admission.conversation_pins().values()} == {"A"}
        assert not (paths.terminal / original.name).exists()
        _enqueue(paths, _ask("B", clock.now))
        clock.now = due - 0.001
        assert dispatch() == 0
        assert admission.snapshot()["total"] == 0
        clock.now = due
        assert dispatch() == 1
        finish_worker()
        assert [item[0] for item in attempts] == ["A", "A"]
        assert attempts[1][2] > attempts[0][2]
        assert read_json_file(original)["active_turn_recovery"]["provider_retry_deadline_at"] == deadline
        assert (paths.inbox / "B.json").exists()
    finally:
        dispatcher.shutdown()


@pytest.mark.parametrize("barrier", ["cancel", "unknown", "stale_attempt", "stale_epoch", "due_after_deadline"])
def test_requeue_requires_current_eligible_original_processing(gateway, barrier):
    paths = gateway.paths
    processing = paths.processing / "original.json"
    payload = {"id": "original", "kind": "ask", "status": "processing", "lease_epoch": 2,
               "execution_attempt_id": "attempt-2", "turn_phase": "open"}
    now = time.time()
    attempt, epoch, deadline = "attempt-2", 2, now + 900
    if barrier == "cancel":
        payload["cancel_requested"] = True
    elif barrier == "unknown":
        payload["execution_outcome"] = {"status": "unknown", "request_id": "original"}
    elif barrier == "stale_attempt":
        attempt = "attempt-1"
    elif barrier == "stale_epoch":
        epoch = 1
    else:
        deadline = now + 5
    write_json_file_atomic(processing, payload)
    resume = recovery.ProviderTransientResume(1, "PROVIDER_UNAVAILABLE", not_before_at=now + 90,
        first_failed_at=now, deadline_at=deadline, expected_execution_attempt_id=attempt, expected_lease_epoch=epoch)
    assert not recovery.requeue_provider_transient_processing(paths, processing, "original", resume)
    assert read_json_file(processing) == payload
    assert not (paths.inbox / processing.name).exists()
    assert not (paths.terminal / processing.name).exists()


def test_restart_keeps_retry_budget_and_does_not_reconfigure_existing_deadline(gateway):
    now = time.time()
    initial = {"id": "A"}
    resume = recovery.ProviderTransientResume(1, "PROVIDER_UNAVAILABLE", not_before_at=now + 90,
        first_failed_at=now - 30, deadline_at=now + 180)
    queued = recovery._provider_transient_requeued_payload(initial, "A", "attempt-1", resume)
    recovery_context = recovery._RecoveryContext(now=now + 120, max_attempts=2,
        timeout_seconds=900, startup=True, agent=gateway.agent, lease_stale_seconds=None)
    queued["active_turn_recovery"] = recovery._active_turn_recovery_marker("A", "attempt-2", queued, recovery_context)
    assert recovery.provider_retry_recovery_times(queued) == (now - 30, now + 180)
    request_context = {
        "agent": gateway.agent, "request": queued, "request_id": "A",
        "request_path": gateway.paths.processing / "A.json",
    }
    with request_execution._provider_retry_scope_for(request_context, request_eligible=lambda: True) as scope:
        assert scope.deadline_wall == now + 180


def test_coordinator_returns_execution_worker_while_p3_stays_occupied(context, monkeypatch, tmp_path):
    from agent_py_agent.agent.gateway_parts.multiprocess_admission import reservation_file
    from agent_py_agent.agent.observability import concurrency_metrics
    from agent_py_agent.tests.test_gateway_durable_dispatch_scope import _enqueue as enqueue_durable
    from agent_py_agent.tests.test_gateway_durable_dispatch_scope import _gate

    gate, agent = _gate(context, monkeypatch)
    receipt = enqueue_durable(context, local=True)
    current = GatewayRunContext(agent, context.paths, tmp_path / "synthetic.yaml",
        coordinator_worker_count=2, control_plane=context)
    dispatcher = gateway_loops._RequestDispatcher(current, context.paths)
    dispatcher._admission_gate = gate
    lifecycle = []
    observe_worker_busy = concurrency_metrics.gateway_worker_busy

    def observe(delta):
        lifecycle.append(delta)
        observe_worker_busy(delta)

    def finish_provider_failure(execution_agent, paths, path, _worker_id, *, claim):
        now = time.time()
        response = {"id": claim.request_id, "kind": "ask", "ok": False, "status": "failed",
                    "provider_transient_resume": {"resume_count": 1, "error_code": "PROVIDER_UNAVAILABLE",
                        "first_failed_at": now, "deadline_at": now + 300, "not_before_at": now + 60}}
        rw._finish_claimed_gateway_request(paths, path, claim.request_id, response,
            execution_agent=execution_agent, expected_execution_attempt_id=claim.execution_attempt_id,
            expected_lease_epoch=claim.lease_epoch)

    monkeypatch.setattr(concurrency_metrics, "gateway_worker_busy", observe)
    monkeypatch.setattr(gateway_loops, "_process_claimed_gateway_request_path", finish_provider_failure)
    try:
        assert rw.dispatch_pending_requests(context.paths, rw.AdmissionLimits(1, 1), dispatcher._submit,
            admission_gate=gate) == 1
        with dispatcher._future_gate:
            futures = tuple(dispatcher._request_futures)
        assert len(futures) == 1
        futures[0].result(timeout=10)
        assert lifecycle == [1, -1]
        pending = read_json_file(context.paths.inbox / f"{receipt.request_id}.json")
        assert pending["status"] == "pending" and pending["active_turn_recovery"]["provider_resume_count"] == 1
        assert pending["queue_transport_source"]["request_id"] == receipt.request_id
        assert pending["queue_transport_source"]["lease_epoch"] == pending["lease_epoch"]
        assert read_json_file(reservation_file(context.paths, receipt.request_id))["state"] == "occupied"
        assert gate.occupied_snapshot()["total"] == 1 and gate.release_settled()["released"] == 0
        assert not (context.paths.terminal / f"{receipt.request_id}.json").exists()
    finally:
        dispatcher._executor.shutdown(wait=True)


@pytest.mark.parametrize(("ok", "lock_kind"), [(True, "turn"), (False, "turn"), (True, "creation"), (True, "creation_pending"), (True, "processing_json"), (False, "projection_index")])
def test_terminal_deadline_hands_off_same_result_when_cleanup_lock_is_held(
    gateway, admission, monkeypatch, tmp_path, ok, lock_kind,
):
    import sqlite3
    from contextlib import ExitStack, closing
    from threading import Event, Thread

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.gateway_parts.io import (
        gateway_request_deadline_scope,
        gateway_turn_transition,
    )
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
    from agent_py_agent.agent.gateway_parts.terminal_closeout_intent import (
        _path,
        read_terminal_closeout,
    )

    paths = gateway.paths
    monkeypatch.setattr(gateway_loops, "admission", admission)
    dispatcher = gateway_loops._RequestDispatcher(
        GatewayRunContext(gateway.agent, paths, tmp_path / "synthetic.yaml"), paths,
    )
    claims = []
    executions = []
    entered, release = Event(), Event()

    def hold_original():
        claim = claims[0][0]
        with ExitStack() as stack:
            if lock_kind == "projection_index":
                index = RecoveryPendingIndex(paths.root)
                paths.terminal.mkdir(parents=True, exist_ok=True)
                index.refresh("terminal", paths.terminal)
                database = stack.enter_context(closing(sqlite3.connect(index.path)))
                database.execute("BEGIN IMMEDIATE")
            elif lock_kind == "processing_json":
                stack.enter_context(locked_json_path(claim.path))
            elif lock_kind == "turn":
                stack.enter_context(gateway_turn_transition(paths, "A"))
            else:
                stack.enter_context(gateway.agent.subagents.creation_guard())
            entered.set()
            assert release.wait(timeout=15)

    def finish_observed_result(agent, gateway_paths, path, _worker, *, claim):
        executions.append(claim.request_id)
        response = {"id": claim.request_id, "kind": "ask", "ok": ok,
                    "status": "done" if ok else "failed", "response": "确定答复" if ok else "",
                    "error_code": "" if ok else "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"}
        closeout_agent = agent if claim.request_id == "A" or lock_kind == "turn" else None
        with gateway_request_deadline_scope(0, cleanup=True):
            rw._finish_claimed_gateway_request(gateway_paths, path, claim.request_id, response,
                execution_agent=closeout_agent, expected_execution_attempt_id=claim.execution_attempt_id,
                expected_lease_epoch=claim.lease_epoch)

    def finish_steps(agent, gateway_paths, path, worker, *, claim, park=True):
        return (yield from _immediate_result(
            finish_observed_result(agent, gateway_paths, path, worker, claim=claim),
        ))

    monkeypatch.setattr(rw, "_process_claimed_gateway_request_path_steps", finish_steps)
    holder = Thread(target=hold_original)
    child_id = capability_id = None
    try:
        _enqueue(paths, _ask("A", time.time()))
        assert rw.dispatch_pending_requests(paths, rw.AdmissionLimits(1, 1), lambda *args: claims.append(args)) == 1
        path = claims[0][0].path
        original = read_json_file(path)
        if lock_kind == "creation_pending":
            from agent_py_agent.tests.test_v13_w4_capability_closeout_multiprocess import _blocked

            child_id, capability_id = _blocked(gateway.agent, "A")
        holder.start()
        assert entered.wait(timeout=3)
        dispatcher._submit(*claims[0])
        with dispatcher._future_gate:
            original_future = next(iter(dispatcher._request_futures))
        original_future.result(timeout=3)
        assert admission.snapshot()["total"] == 0
        terminal_path = paths.terminal / path.name
        creation_locked = lock_kind in {"creation", "creation_pending"}
        if creation_locked:
            terminal = read_json_file(terminal_path)
            assert terminal["execution_attempt_id"] == original["execution_attempt_id"]
            assert terminal["lease_epoch"] == original["lease_epoch"]
            assert terminal["terminal_response"]["response"] == "确定答复"
            proof = terminal["capability_closeout"]
            assert proof["terminal_response"] == terminal["terminal_response"]
            assert not path.exists()
            assert not _path(paths, "A", original["execution_attempt_id"]).exists()
            if child_id:
                child = gateway.agent.subagents.load(child_id)
                assert child.status == "BLOCKED"
                assert [(req.id, req.status) for req in child.capability_requests] == [(capability_id, "OPEN")]
                assert proof["snapshot_pending"] and not proof["acknowledged"]
                children = proof["selection_boundary"]["children"]
                assert set(children) == {child_id}
                assert children[child_id]["open_indices"] == [0]
            else:
                assert proof["acknowledged"] and not proof["snapshot_pending"]
                assert proof["selection_boundary"]["children"] == {}
        else:
            _, preserved_response = read_terminal_closeout(paths, original)
            assert preserved_response["response"] == ("确定答复" if ok else "")
            assert not terminal_path.exists()

        if lock_kind == "projection_index":
            # 全库写事务阻断所有 canonical 登记。先释放它，再验证同进程补交。
            release.set()
            holder.join(timeout=3)
            assert not holder.is_alive()
        _enqueue(paths, _ask("C", time.time(), owner="owner-c", session="C"))
        assert rw.dispatch_pending_requests(paths, rw.AdmissionLimits(1, 1), dispatcher._submit) == 1
        with dispatcher._future_gate:
            other = next(item for item in dispatcher._request_futures if item is not original_future)
        other.result(timeout=3)
        assert (paths.terminal / "C.json").exists()
        assert executions == ["A", "C"]
    finally:
        release.set()
        if holder.ident is not None:
            holder.join(timeout=3)
        dispatcher._executor.shutdown(wait=True)

    report = recovery.recover_gateway_processing_requests_report(paths, startup=False, agent=gateway.agent)
    assert not report.load_errors, report.load_errors
    assert report.summary["archived"] == (0 if creation_locked else 1)
    if child_id:
        _, errors = recovery.repair_gateway_terminal_projections(paths, agent=gateway.agent, full_scan=True)
        assert not errors, errors
    terminal = read_json_file(paths.terminal / path.name)
    assert terminal["execution_attempt_id"] == original["execution_attempt_id"]
    assert terminal["lease_epoch"] == original["lease_epoch"]
    assert terminal["terminal_response"]["ok"] is ok
    assert terminal["terminal_response"]["response"] == ("确定答复" if ok else "")
    assert terminal["terminal_response"]["error_code"] == (
        "" if ok else "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"
    )
    assert not _path(paths, "A", original["execution_attempt_id"]).exists()
    if child_id:
        child = gateway.agent.subagents.load(child_id)
        assert child.status == "CANCELLED"
        assert [(req.id, req.status) for req in child.capability_requests] == [(capability_id, "CLOSED")]
        assert terminal["capability_closeout"]["requests"] == {child_id: [capability_id]}
        assert terminal["capability_closeout"]["acknowledged"] is True
        again = recovery.recover_gateway_processing_requests_report(paths, agent=gateway.agent)
        assert not again.load_errors and again.summary["archived"] == 0
        _, errors = recovery.repair_gateway_terminal_projections(paths, agent=gateway.agent, full_scan=True)
        assert not errors, errors
        assert read_json_file(paths.terminal / path.name) == terminal
        assert gateway.agent.subagents.load(child_id) == child
    assert executions == ["A", "C"]
