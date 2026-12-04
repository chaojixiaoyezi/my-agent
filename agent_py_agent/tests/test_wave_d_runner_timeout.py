"""用可控交错验证 runner 超时的退出、信号与换轮合同。"""
from __future__ import annotations

import errno
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runner import session_pool, worker
from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.common import capacity_profile, subprocess_admission
from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.models import SubAgentRunnerResult
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start
from agent_py_agent.agent.subagents.services import agent_run_state
from agent_py_agent.agent.subagents.task_control import (
    TaskControlError,
    control_task,
    task_control_record,
)
from agent_py_agent.cli.common import make_agent
from agent_py_agent.tests.test_rework_r9_cli_task_control import _args, _seed

_WAIT = 15.0
_TIMEOUT_BUDGET = 18.75


@pytest.fixture
def blocked_runner(tmp_path, monkeypatch):
    agent = make_agent(_args(tmp_path))
    child = agent.subagents.create_run(goal="等待超时回归控制", thought="", plan=["等待"])
    attempt = reserve_runner_start(agent.subagents, child.id)
    entered, expire, release, cleanup = (threading.Event() for _ in range(4))
    threads = []
    actual_join = threading.Thread.join
    actual_wait = threading.Event.wait

    def reach_deadline(thread, timeout=None):
        if timeout == _TIMEOUT_BUDGET:
            assert entered.wait(_WAIT)
            assert expire.wait(_WAIT)
            assert thread is threads[0] and thread.is_alive()
            return
        return actual_join(thread, timeout)

    def wait_to_deadline(event, timeout=None):
        if timeout == _TIMEOUT_BUDGET:
            assert entered.wait(_WAIT)
            assert expire.wait(_WAIT)
            assert threads[0].is_alive()
            return event.is_set()
        return actual_wait(event, timeout)

    def run_subagent(*, params):
        assert params.attempt_id == attempt
        threads.append(threading.current_thread())
        entered.set()
        assert release.wait(_WAIT)
        raise InterruptedError("原执行轮退出")

    monkeypatch.setattr(threading.Thread, "join", reach_deadline)
    monkeypatch.setattr(threading.Event, "wait", wait_to_deadline)
    host = SimpleNamespace(
        subagents=agent.subagents,
        config=agent.config,
        home_paths=agent.home_paths,
        conversation_store=agent.conversation_store,
        tools=SimpleNamespace(close_mcp_clients=cleanup.set),
        run_subagent=run_subagent,
    )
    monkeypatch.setattr(worker, "_build_worker_agent", lambda *_: host)
    params = worker.RunSubagentWorkerParams(
        config=agent.config, root=tmp_path, run_id=child.id, instruction="", dry_run=False,
        max_cards=1, probe=False, retry_reason="", expected_attempt_id=attempt, timeout_seconds=_TIMEOUT_BUDGET,
    )
    try:
        yield SimpleNamespace(
            agent=agent, host=host, manager=agent.subagents, run_id=child.id, attempt=attempt,
            params=params, entered=entered, expire=expire, release=release, cleanup=cleanup, threads=threads,
        )
    finally:
        expire.set()
        release.set()
        for thread in threads:
            actual_join(thread, _WAIT)


@pytest.mark.parametrize(
    "exit_case", ["normal", "late_unconfirmed", "cleanup_error", "confirm_write_error"],
)
def test_paused_timed_out_runner_confirms_only_after_original_thread_and_cleanup_exit(
    blocked_runner, monkeypatch, exit_case,
):
    case = blocked_runner
    gate = subprocess_admission.SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(capacity_profile, "is_gateway_hosted", lambda: True)
    monkeypatch.setattr(subprocess_admission, "global_runner_admission", lambda: gate)
    initial_write = session_pool._record_runner_session
    finished = threading.Event()
    terminal = []
    first_failed, retry_entered, allow_retry, observed_exit = (threading.Event() for _ in range(4))
    cannot_confirm = exit_case in {"late_unconfirmed", "cleanup_error"}
    if cannot_confirm:
        original_ticker = session_pool._HeartbeatTicker
        def observe_deferred_decision(lease, tick, *, interval=None, **kwargs):
            if lease.attempt_id != case.attempt or interval is None:
                return original_ticker(lease, tick, interval=interval, **kwargs)

            def track_decision():
                exited_before_tick = not case.threads[0].is_alive()
                try:
                    return tick()
                finally:
                    if exited_before_tick:
                        observed_exit.set()

            return original_ticker(lease, track_decision, interval=interval, **kwargs)

        monkeypatch.setattr(session_pool, "_HeartbeatTicker", observe_deferred_decision)

    if exit_case == "late_unconfirmed":
        original_run = case.host.run_subagent
        error = BoundedCallExitUnconfirmedError("provider", "worker_exit_unconfirmed")

        def raise_late_error(*, params):
            try:
                original_run(params=params)
            except InterruptedError:
                raise error from None

        case.host.run_subagent = raise_late_error

    if exit_case == "cleanup_error":
        def fail_mcp_cleanup():
            case.cleanup.set()
            raise OSError(errno.EIO, "注入 MCP 清理失败")

        case.host.tools.close_mcp_clients = fail_mcp_cleanup

    if exit_case == "confirm_write_error":
        original_atomic_write = agent_run_state.write_private_json_file_atomic
        canonical = Path(case.manager.load(case.run_id).attributes["canonical_state_ref"])

        def fail_first_confirmation(path, payload, *args, **kwargs):
            cleanup = (payload.get("attributes", {}).get("task_control") or {}).get("cleanup") or {}
            if Path(path) == canonical and cleanup.get("state") == "confirmed" and not first_failed.is_set():
                first_failed.set()
                raise OSError(errno.EIO, "注入暂停清理确认落盘失败")
            return original_atomic_write(path, payload, *args, **kwargs)

        monkeypatch.setattr(agent_run_state, "write_private_json_file_atomic", fail_first_confirmation)

    def observe_terminal_write(lease, session, *, status, **kwargs):
        if lease.attempt_id != case.attempt or status == "running":
            return initial_write(lease, session, status=status, **kwargs)
        terminal.append((status, case.threads[0].is_alive(), case.cleanup.is_set()))
        if exit_case == "confirm_write_error" and len(terminal) == 2:
            retry_entered.set()
            assert allow_retry.wait(_WAIT)
        result = initial_write(lease, session, status=status, **kwargs)
        if exit_case != "confirm_write_error" or len(terminal) == 2:
            finished.set()
        return result

    monkeypatch.setattr(session_pool, "_record_runner_session", observe_terminal_write)

    with ThreadPoolExecutor(max_workers=1) as pool:
        outer = pool.submit(worker._run_subagent_worker, case.params)
        try:
            assert case.entered.wait(_WAIT)
            session = case.manager.load(case.run_id).attributes["runner_session"]
            paused = control_task(case.agent, case.run_id, action="pause")
            assert (paused["outcome"], paused["cleanup_state"]) == ("applied", "pending")
            repo = case.manager.runtime_db
            events = repo.events_for_attempt(case.attempt, limit=100)
            assert any(
                row["event_type"] == "agent_run.completed" and row["payload"]["runtime_source"] == "task_control"
                for row in events
            )
            case.expire.set()
            outer.result(timeout=_WAIT)
            assert case.threads[0].is_alive()
            assert (gate.snapshot()["active"], gate.snapshot()["unconfirmed"]) == (0, 1)
            task = case.manager.load(case.run_id)
            assert task.status == "PAUSED"
            assert task_control_record(task)["cleanup"] == {"state": "pending", "attempt_id": case.attempt}
            assert task.attributes["runner_session"]["session_id"] == session["session_id"]
            assert task.attributes["runner_session"]["ended_at"] == 0
            assert not finished.is_set()
            with pytest.raises(TaskControlError) as blocked:
                control_task(case.agent, case.run_id, action="resume")
            assert blocked.value.code == "TASK_CLEANUP_UNCONFIRMED"
        finally:
            case.expire.set()
            case.release.set()

        if cannot_confirm:
            assert observed_exit.wait(_WAIT)
            assert case.cleanup.is_set() and not case.threads[0].is_alive()
            assert not terminal and not finished.is_set()
            task = case.manager.load(case.run_id)
            assert task_control_record(task)["cleanup"] == {"state": "pending", "attempt_id": case.attempt}
            assert task.attributes["runner_session"]["ended_at"] == 0
            with pytest.raises(TaskControlError) as blocked:
                control_task(case.agent, case.run_id, action="resume")
            assert blocked.value.code == "TASK_CLEANUP_UNCONFIRMED"
            return

        if exit_case == "confirm_write_error":
            try:
                assert retry_entered.wait(_WAIT) and first_failed.is_set()
                task = case.manager.load(case.run_id)
                assert task_control_record(task)["cleanup"] == {"state": "pending", "attempt_id": case.attempt}
                assert task.attributes["runner_session"]["ended_at"] == 0
                with pytest.raises(TaskControlError) as blocked:
                    control_task(case.agent, case.run_id, action="resume")
                assert blocked.value.code == "TASK_CLEANUP_UNCONFIRMED"
            finally:
                allow_retry.set()

        assert finished.wait(_WAIT)
        assert len(terminal) == (2 if exit_case == "confirm_write_error" else 1)
        assert all(attempt[1:] == (False, True) for attempt in terminal)
        task = case.manager.load(case.run_id)
        cleanup = task_control_record(task)["cleanup"]
        final_session = task.attributes["runner_session"]
        assert (cleanup["state"], cleanup["attempt_id"], cleanup["session_id"]) == (
            "confirmed", case.attempt, session["session_id"],
        )
        assert final_session["session_id"] == session["session_id"]
        assert final_session["status"] == terminal[0][0] and final_session["ended_at"] > 0
        slot = gate.acquire("other-owner", kind="runner", timeout_seconds=_WAIT)
        gate.release(slot)
        assert gate.snapshot()["unconfirmed"] == 0
        assert control_task(case.agent, case.run_id, action="resume")["status"] == "PENDING"


@pytest.mark.parametrize("fail_phase", ["result", "abandon"])
def test_timeout_canonical_write_error_still_sets_event_and_signals_exact_attempt(tmp_path, monkeypatch, fail_phase):
    agent, child, attempt = _seed(tmp_path)
    manager = agent.subagents
    canonical = Path(manager.load(child.id).attributes["canonical_state_ref"])
    params = worker.RunSubagentWorkerParams(
        config=AgentConfig(), root=tmp_path, run_id=child.id, instruction="", dry_run=False,
        max_cards=1, probe=False, retry_reason="", admission=worker.RunnerAdmissionContext(),
        timeout_seconds=_TIMEOUT_BUDGET,
    )
    name = f"subagent-runner-attempt:{child.id}:{attempt}"
    sibling_name = f"subagent-runner-attempt:{child.id}:other-attempt"
    timeout_requested, release, ready, sibling_ready = (threading.Event() for _ in range(4))
    signals, observations, failed = [], {}, []
    phase = "result"
    disk_error = OSError(errno.EIO, "注入 canonical 超时写盘失败")
    write = agent_run_state.write_private_json_file_atomic
    abandon = manager.lifecycle.abandon_runner_attempt
    signal = interrupt.interrupt_by_name

    def fail_canonical_write(path, payload, *args, **kwargs):
        if Path(path) == canonical and phase == fail_phase and not failed:
            failed.append(phase)
            raise disk_error
        return write(path, payload, *args, **kwargs)

    def begin_abandon(*args, **kwargs):
        nonlocal phase
        phase = "abandon"
        return abandon(*args, **kwargs)

    def observe_signal(target):
        signals.append((target, timeout_requested.is_set()))
        return signal(target)

    def hold_registered(token, registered):
        with interrupt.register_interruptible(token):
            registered.set()
            if release.wait(_WAIT):
                observations[token] = interrupt.is_interrupted()

    monkeypatch.setattr(agent_run_state, "write_private_json_file_atomic", fail_canonical_write)
    monkeypatch.setattr(manager.lifecycle, "abandon_runner_attempt", begin_abandon)
    monkeypatch.setattr(interrupt, "interrupt_by_name", observe_signal)
    original = threading.Thread(target=hold_registered, args=(name, ready), daemon=True)
    sibling = threading.Thread(target=hold_registered, args=(sibling_name, sibling_ready), daemon=True)
    original.start()
    sibling.start()
    try:
        assert ready.wait(_WAIT) and sibling_ready.wait(_WAIT)
        with pytest.raises(OSError) as caught:
            worker._close_timed_out_worker(
                agent, params, attempt, original, timeout_requested, name,
            )
        assert caught.value is disk_error
        assert failed == [fail_phase]
        assert params.admission.unexited_thread is original and original.is_alive()
        assert timeout_requested.is_set()
        assert signals == [(name, True)]
    finally:
        release.set()
        original.join(_WAIT)
        sibling.join(_WAIT)

    assert observations == {name: True, sibling_name: False}


@pytest.mark.parametrize("write_errno", [errno.EIO, errno.EINTR], ids=["io-error", "interrupted-write"])
def test_worker_exposes_timeout_persistence_failure_without_settling_active_attempt(
    blocked_runner, monkeypatch, write_errno,
):
    case = blocked_runner
    canonical = Path(case.manager.load(case.run_id).attributes["canonical_state_ref"])
    original_write = agent_run_state.write_private_json_file_atomic
    disk_error = OSError(write_errno, "注入原 worker 超时落盘错误")
    failed, outer_failed, heartbeat_after_error = (threading.Event() for _ in range(3))
    active_heartbeat = session_pool._heartbeat_tick

    def observe_heartbeat(lease, session):
        after_error = outer_failed.is_set() and lease.attempt_id == case.attempt
        stopped = active_heartbeat(lease, session)
        if after_error and not stopped:
            heartbeat_after_error.set()
        return stopped

    def fail_timeout_only(path, payload, *args, **kwargs):
        if Path(path) == canonical and case.expire.is_set() and not failed.is_set():
            failed.set()
            raise disk_error
        return original_write(path, payload, *args, **kwargs)

    monkeypatch.setattr(agent_run_state, "write_private_json_file_atomic", fail_timeout_only)
    monkeypatch.setattr(session_pool, "_heartbeat_tick", observe_heartbeat)
    with ThreadPoolExecutor(max_workers=1) as pool:
        outer = pool.submit(worker._run_subagent_worker, case.params)
        try:
            assert case.entered.wait(_WAIT)
            case.expire.set()
            with pytest.raises(RuntimeError) as caught:
                outer.result(timeout=_WAIT)
            assert caught.value.error_code == "RUNNER_TIMEOUT_PERSISTENCE_FAILED"
            assert caught.value.attempt_id == case.attempt
            assert caught.value.__cause__ is disk_error
            assert failed.is_set() and case.threads[0].is_alive()
            task = case.manager.load(case.run_id)
            assert (task.status, task.runner_active_attempt_id) == ("RUNNING", case.attempt)
            assert case.manager.runtime_db.get_attempt(case.attempt)["status"] == "running"
            original_session = task.attributes["runner_session"]
            assert original_session["ended_at"] == 0
            outer_failed.set()
            assert heartbeat_after_error.wait(_WAIT)
            current_session = case.manager.load(case.run_id).attributes["runner_session"]
            assert current_session["session_id"] == original_session["session_id"]
            assert current_session["heartbeat_at"] > original_session["heartbeat_at"]
            assert current_session["ended_at"] == 0 and case.threads[0].is_alive()
        finally:
            case.expire.set()
            case.release.set()


def test_late_timeout_reconcile_leaves_running_retry_and_events_unchanged(blocked_runner, monkeypatch):
    case = blocked_runner
    entered_reconcile, continue_reconcile, original_session_finished = (
        threading.Event() for _ in range(3)
    )
    reconcile = worker._reconcile_timed_out_runner
    initial_write = session_pool._record_runner_session

    def observe_original_exit(lease, session, *, status, **kwargs):
        try:
            return initial_write(lease, session, status=status, **kwargs)
        finally:
            if lease.attempt_id == case.attempt and status != "running":
                original_session_finished.set()


    def let_retry_start(*args, **kwargs):
        entered_reconcile.set()
        assert continue_reconcile.wait(_WAIT)
        return reconcile(*args, **kwargs)

    monkeypatch.setattr(worker, "_reconcile_timed_out_runner", let_retry_start)
    monkeypatch.setattr(session_pool, "_record_runner_session", observe_original_exit)
    manager = case.manager
    repo = manager.runtime_db
    with ThreadPoolExecutor(max_workers=1) as pool:
        outer = pool.submit(worker._run_subagent_worker, case.params)
        try:
            assert case.entered.wait(_WAIT)
            case.expire.set()
            assert entered_reconcile.wait(_WAIT)
            original = manager.load(case.run_id)
            assert original.status == "TIMEOUT"
            assert original.runner_active_attempt_id == "" and case.attempt in original.runner_abandoned_attempt_ids
            successor = manager.lifecycle.prepare_runner_attempt(case.run_id, retry_reason="验证超时重试")
            retry_id = successor.runner_active_attempt_id
            assert retry_id and retry_id != case.attempt
            lease = session_pool.RunnerSessionPoolLease(
                manager, case.run_id, attempt_id=retry_id, interval_seconds=60,
            )
            with session_pool.runner_session_lease(lease) as retry_session:
                canonical = Path(successor.attributes["canonical_state_ref"])
                run = repo.agent_run_for_run_id(case.run_id)
                assert run["current_attempt_id"] == retry_id
                assert repo.get_attempt(retry_id)["status"] == "running"
                before = canonical.read_bytes()
                events = repo.events_for_agent_run(run["agent_run_id"])
                continue_reconcile.set()
                assert outer.result(timeout=_WAIT).status == "TIMEOUT"
                current = manager.load(case.run_id)
                assert (current.status, current.runner_active_attempt_id) == ("RUNNING", retry_id)
                assert current.attributes["runner_session"]["session_id"] == retry_session["session_id"]
                assert canonical.read_bytes() == before
                assert not original_session_finished.is_set()
                case.release.set()
                assert original_session_finished.wait(_WAIT)
                assert canonical.read_bytes() == before
                assert repo.events_for_agent_run(run["agent_run_id"]) == events
                assert repo.agent_run_for_run_id(case.run_id) == run
                assert repo.get_attempt(retry_id)["status"] == "running"
        finally:
            case.expire.set()
            continue_reconcile.set()
            case.release.set()


@pytest.mark.parametrize("unconfirmed", [False, True], ids=["returned_result", "unconfirmed_exit"])
def test_business_outcome_precedes_slow_mcp_cleanup_at_deadline(blocked_runner, monkeypatch, unconfirmed):
    case = blocked_runner
    gate = subprocess_admission.SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(capacity_profile, "is_gateway_hosted", lambda: True)
    monkeypatch.setattr(subprocess_admission, "global_runner_admission", lambda: gate)
    business_result = SubAgentRunnerResult(
        run_id=case.run_id, dry_run=False, ok=True, status="DONE",
        verification_status="UNVERIFIED", message="业务调用已经返回",
    )
    business_error = BoundedCallExitUnconfirmedError("provider", "worker_exit_unconfirmed")
    cleanup_entered, session_exited = threading.Event(), threading.Event()
    initial_write = session_pool._record_runner_session

    def run_subagent(*, params):
        assert params.attempt_id == case.attempt
        case.threads.append(threading.current_thread())
        case.entered.set()
        if unconfirmed:
            raise business_error
        return business_result

    def slow_cleanup():
        cleanup_entered.set()
        if case.release.wait(_WAIT):
            case.cleanup.set()

    def observe_exit(lease, session, *, status, **kwargs):
        result = initial_write(lease, session, status=status, **kwargs)
        if lease.attempt_id == case.attempt and status != "running":
            session_exited.set()
        return result

    case.host.run_subagent = run_subagent
    case.host.tools.close_mcp_clients = slow_cleanup
    monkeypatch.setattr(session_pool, "_record_runner_session", observe_exit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        outer = pool.submit(worker._run_subagent_worker, case.params)
        try:
            assert cleanup_entered.wait(_WAIT)
            case.expire.set()
            if unconfirmed:
                with pytest.raises(BoundedCallExitUnconfirmedError) as caught:
                    outer.result(timeout=_WAIT)
                assert caught.value is business_error
            else:
                assert outer.result(timeout=_WAIT) is business_result
            assert case.threads[0].is_alive()
            assert not case.cleanup.is_set() and not session_exited.is_set()
            assert (gate.snapshot()["active"], gate.snapshot()["unconfirmed"]) == (0, 1)
            task = case.manager.load(case.run_id)
            assert (task.status, task.runner_active_attempt_id) == ("RUNNING", case.attempt)
            assert case.manager.runtime_db.get_attempt(case.attempt)["status"] == "running"
            assert task.attributes["runner_session"]["ended_at"] == 0
        finally:
            case.expire.set()
            case.release.set()

        slot = gate.acquire("other-owner", kind="runner", timeout_seconds=_WAIT)
        gate.release(slot)
        assert case.cleanup.is_set() and not case.threads[0].is_alive()
        if unconfirmed:
            task = case.manager.load(case.run_id)
            assert (task.status, task.runner_active_attempt_id) == ("RUNNING", case.attempt)
            assert task.attributes["runner_session"]["ended_at"] == 0
            assert not session_exited.is_set()
        else:
            assert session_exited.wait(_WAIT)
            assert case.manager.load(case.run_id).attributes["runner_session"]["ended_at"] > 0
