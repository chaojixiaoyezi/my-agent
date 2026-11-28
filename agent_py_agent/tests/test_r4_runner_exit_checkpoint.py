"""w05 的 runner 已逻辑取消；只有原执行体退出回执可以填补会话缺口。"""
import errno
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runner import session_pool
from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.gateway_parts.control_operation_service import drain_stop_obligations
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.subagents.services.persistence import service
from agent_py_agent.tests.test_r3_stop_runner_proofs import _queued_child
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _receipt_path,
    _request,
    _stop,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def _prepare(manager, child):
    task = manager.lifecycle.prepare_runner_attempt(child.id)
    run = manager.runtime_db.agent_run_for_run_id(child.id)
    attempt = manager.runtime_db.get_attempt(task.runner_active_attempt_id)
    assert run is not None and attempt is not None
    assert run["run_id"] == child.id and run["current_attempt_id"] == attempt["attempt_id"]
    assert run["agent_run_id"] == attempt["agent_run_id"] and attempt["status"] == "running"
    return task


@pytest.fixture
def unpublished_exit(gateway, monkeypatch, request):
    agent, _, _ = gateway
    manager = agent.subagents
    _, child = _queued_child(gateway)
    prepared = _prepare(manager, child)
    attempt = prepared.runner_active_attempt_id
    canonical = Path(prepared.attributes["canonical_state_ref"])
    entered, release, lost = Future(), Event(), []
    raw_failures = []
    if getattr(request, "param", "") == "storage_unavailable":
        remember = manager.runtime_db.remember_runner_session_exit

        def fail_during_same_outage(row):
            if lost and row["run_id"] == child.id and row["attempt_id"] == attempt:
                raw_failures.append(row["session_id"])
                raise OSError(errno.EIO, "同一存储窗口不能写入原始退出凭证")
            return remember(row)

        monkeypatch.setattr(manager.runtime_db, "remember_runner_session_exit", fail_during_same_outage)
    save = service.write_private_json_file_atomic

    def fail_original_terminal_write(path, payload, *args, **kwargs):
        row = (payload.get("attributes") or {}).get("runner_session") or {}
        if (path == canonical and row.get("run_id") == child.id and row.get("attempt_id") == attempt
                and row.get("status") == "completed" and not lost):
            lost.append(dict(row))
            raise OSError(errno.EIO, "注入原会话的单次终态写盘失败")
        return save(path, payload, *args, **kwargs)

    monkeypatch.setattr(service, "write_private_json_file_atomic", fail_original_terminal_write)
    lease = session_pool.RunnerSessionPoolLease(manager, child.id, attempt_id=attempt, launch_id="launch-original")

    def run_original():
        try:
            with session_pool.runner_session_lease(lease) as session:
                entered.set_result(session["session_id"])
                assert release.wait(15)
        except BaseException as error:
            if not entered.done():
                entered.set_exception(error)
            raise

    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(run_original)
        try:
            session_id = entered.result(timeout=10)
            code, body = _stop(gateway, "stop-w05-original")
            assert (code, body["control_state"]) == (202, "stop_convergence_pending"), body
            op = body["operation_id"]
            manifest = read_json_file(_receipt_path(gateway, op))["stop_manifest"]
            assert ["request", child.id, attempt, session_id] in manifest["runner_refs"]
            stopped = agent.prepare_request_subagent_stop("request", reason="conversation_user_stop")
            assert not stopped.unconfirmed
            record = manager.load(child.id)
            stop_proof = record.attributes["cancel_subagents"]["stop_receipt"]
            assert (stop_proof["schema"], stop_proof["run_id"], stop_proof["attempt_id"]) == (
                "runner-stop.v1", child.id, attempt)
            assert stop_proof["runner_session_ids"] == [session_id]
            assert record.status == "CANCELLED"
            assert record.attributes["runner_session"]["status"] == "running"
            assert record.attributes["runner_session"]["ended_at"] == 0
        finally:
            release.set()
        active.result(timeout=10)
    assert len(lost) == 1 and lost[0]["session_id"] == session_id
    return SimpleNamespace(manager=manager, run=child.id, attempt=attempt, session=session_id,
                           original=lost[0], op=op, canonical=canonical, raw_failures=raw_failures)


def test_stop_lane_commits_only_the_original_runner_exit(gateway, unpublished_exit):
    case = unpublished_exit
    agent, paths, _ = gateway
    before = case.manager.load(case.run).attributes["runner_session"]
    assert before["status"] == "running" and before["ended_at"] == 0
    assert case.manager.load(case.run).attributes["runner_session"] == before
    drain_stop_obligations(agent, paths)
    code, receipt = _request(gateway, "GET", f"/control-status/{case.op}")
    assert (code, receipt["control_state"]) == (200, "completed"), receipt
    final = case.manager.load(case.run)
    assert final.status == "CANCELLED"
    session = final.attributes["runner_session"]
    assert (session["run_id"], session["attempt_id"], session["session_id"], session["launch_id"]) == (
        case.run, case.attempt, case.session, "launch-original")
    assert session["status"] == "completed" and session["ended_at"] == case.original["ended_at"] > 0
    before_replay = case.canonical.read_bytes()
    checkpoint_ids = _event_ids(case.manager, case.run)
    assert len(checkpoint_ids) == 1
    drain_stop_obligations(agent, paths)
    assert case.canonical.read_bytes() == before_replay
    assert _event_ids(case.manager, case.run) == checkpoint_ids


def test_same_session_with_different_launch_cannot_consume_exit(gateway, unpublished_exit):
    case = unpublished_exit
    for attempt, sid in (("another-attempt", case.session), (case.attempt, "another-session")):
        assert not case.manager.persistence.checkpoint_runner_exits([(case.run, attempt, sid)])
    case.manager.mutate(case.run, lambda task: task.attributes["runner_session"].update(launch_id="other-launch"))
    before = case.canonical.read_bytes()
    assert not case.manager.persistence.checkpoint_runner_exits([(case.run, case.attempt, case.session)])
    assert case.canonical.read_bytes() == before
    drain_stop_obligations(gateway[0], gateway[1])
    assert case.manager.load(case.run).attributes["runner_session"]["ended_at"] == 0
    code, receipt = _request(gateway, "GET", f"/control-status/{case.op}")
    assert (code, receipt["control_state"]) == (200, "stop_convergence_pending"), receipt


def test_unconfirmed_bounded_call_is_not_a_physical_exit(gateway):
    agent, paths, _ = gateway
    manager = agent.subagents
    _, child = _queued_child(gateway)
    attempt = _prepare(manager, child).runner_active_attempt_id
    lease = session_pool.RunnerSessionPoolLease(manager, child.id, attempt_id=attempt, launch_id="blocked-launch")
    error = BoundedCallExitUnconfirmedError("test-call", "worker_exit_unconfirmed")
    with pytest.raises(BoundedCallExitUnconfirmedError) as caught:
        with session_pool.runner_session_lease(lease) as session:
            code, body = _stop(gateway, "stop-unconfirmed")
            assert (code, body["control_state"]) == (202, "stop_convergence_pending"), body
            assert not agent.prepare_request_subagent_stop("request", reason="conversation_user_stop").unconfirmed
            raise error
    assert caught.value is error
    assert not manager.persistence.checkpoint_runner_exits([(child.id, attempt, session["session_id"])])
    drain_stop_obligations(agent, paths)
    current = manager.load(child.id).attributes["runner_session"]
    assert current["status"] == "running" and current["ended_at"] == 0
    code, receipt = _request(gateway, "GET", f"/control-status/{body['operation_id']}")
    assert (code, receipt["control_state"]) == (200, "stop_convergence_pending"), receipt


def _event_ids(manager, run_id):
    repo = manager.runtime_db
    run = repo.agent_run_for_run_id(run_id)
    return [row["event_id"] for row in repo.events_for_agent_run(run["agent_run_id"], event_type="runner_session_exit")]


@pytest.mark.parametrize("unpublished_exit", ["storage_unavailable"], indirect=True)
def test_no_durable_exit_witness_keeps_stop_unconfirmed(gateway, unpublished_exit):
    case = unpublished_exit
    assert case.raw_failures == [case.session]
    assert not _event_ids(case.manager, case.run)
    drain_stop_obligations(gateway[0], gateway[1])
    row = case.manager.load(case.run)
    assert row.status == "CANCELLED" and row.attributes["runner_session"]["ended_at"] == 0
    code, receipt = _request(gateway, "GET", f"/control-status/{case.op}")
    assert (code, receipt["control_state"]) == (200, "stop_convergence_pending"), receipt


def test_normally_persisted_runner_exit_adds_no_checkpoint(gateway):
    agent, _, _ = gateway
    manager = agent.subagents
    _, child = _queued_child(gateway)
    attempt = _prepare(manager, child).runner_active_attempt_id
    with session_pool.runner_session_lease(session_pool.RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)):
        pass
    assert manager.load(child.id).attributes["runner_session"]["status"] == "completed"
    assert not _event_ids(manager, child.id)



def test_busy_original_canonical_waits_for_next_stop_lane_step(gateway, unpublished_exit):
    from agent_py_agent.agent.common.json_io import locked_json_path

    case = unpublished_exit
    path = service._canonical_state_guard_path(case.manager.workspace, case.manager.load(case.run))
    held, release = Event(), Event()

    def hold_original():
        with locked_json_path(path):
            held.set()
            assert release.wait(10)

    with ThreadPoolExecutor(2) as workers:
        holder = workers.submit(hold_original)
        try:
            assert held.wait(5)
            checkpoint = workers.submit(case.manager.persistence.checkpoint_runner_exits, [(case.run, case.attempt, case.session)])
            assert checkpoint.result(timeout=2) is False
            assert case.manager.load(case.run).attributes["runner_session"]["ended_at"] == 0
        finally:
            release.set()
        holder.result(timeout=5)
    drain_stop_obligations(gateway[0], gateway[1])
    code, observed = _request(gateway, "GET", f"/control-status/{case.op}")
    assert (code, observed["control_state"]) == (200, "completed")
    assert case.manager.load(case.run).attributes["runner_session"]["ended_at"] == case.original["ended_at"]
