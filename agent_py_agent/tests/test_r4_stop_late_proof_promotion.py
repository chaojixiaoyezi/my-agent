"""原代 runner 四证在冻结的延窗内到齐时才自动晋升，回执和数量皆幂等。"""

import errno
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence as stop
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.tests.test_r3_stop_runner_proofs import _hold_pending_write, _queued_child
from agent_py_agent.tests.test_s1_stop_obligation_self_heal import _Clock
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _hold_queued_settlement,
    _obligations,
    _queued,
    _receipt_path,
    _request,
    _stop,
    _thread,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


def test_pending_runner_inventory_recovers_inside_original_late_window(gateway, monkeypatch):
    agent, paths, _ = gateway
    clock = _Clock()
    monkeypatch.setattr(stop, "time", clock)
    monkeypatch.setattr(operations, "time", clock)
    _, child = _queued_child(gateway)
    manager = agent.subagents
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
        clock.now = time.time()
        with _hold_pending_write(manager, child, monkeypatch):
            code, body = _stop(gateway, "pending-runner-late-proof")
            assert code == 202
            operation_id = body["operation_id"]
            receipt_path = _receipt_path(gateway, operation_id)
            draft = read_json_file(receipt_path)["stop_manifest"]
            assert draft["pending_runner_freeze"] and draft["runner_refs"] == []
            clock.now = draft["stop_started_at"] + stop.STOP_CONVERGENCE_DEADLINE_SECONDS + 1
            operations.drain_stop_obligations(agent, paths)
            interim = read_json_file(receipt_path)
            assert interim["state"] == "physical_exit_unconfirmed"
            assert not interim["result"]["details"]["convergence"]["proofs"]["physical_exit"]
            assert _obligations(gateway) == [operation_id]
    clock.now += 3
    operations.drain_stop_obligations(agent, paths)
    result = read_json_file(receipt_path)
    assert result["state"] == "completed" and not _obligations(gateway)
    proof = result["result"]["details"]["convergence"]
    assert proof["proofs"] == _ALL_PROVEN and proof["late_proof_at"] == clock.now
    assert result["stop_manifest"]["runner_refs"] == [["request", child.id, attempt, session["session_id"]]]


def test_concurrent_session_stops_collect_all_original_proofs(gateway, monkeypatch):
    agent, paths, _ = gateway
    cases = []
    for index in range(8):
        session, request_id = f"session-{index}", f"request-{index}"
        thread = agent.conversation_store.threads.get_or_create({
            "channel": "feishu", "channel_conversation_id": session, "channel_user_id": "u-1",
            "canonical_user_id": "u-1", "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir),
        })
        path = _queued(gateway, thread, request_id)
        payload = read_json_file(path)
        payload["conversation"]["channel_conversation_id"] = session
        write_json_file_atomic(path, payload)
        cases.append((session, request_id))

    release = _hold_queued_settlement(monkeypatch)

    def send(case):
        session, request_id = case
        return _request(gateway, "POST", "/client/turn-stop", {
            "conversation_id": session, "message_id": f"stop-{request_id}", "scope": "session",
        })
    with ThreadPoolExecutor(4) as workers:
        submitted = list(workers.map(send, cases))
    for (_, request_id), (status, body) in zip(cases, submitted, strict=True):
        assert status == 202 and body["control_state"] in {
            "prepared", "executing", "stop_convergence_pending",
        }, body
        stored = read_json_file(_receipt_path(gateway, body["operation_id"]))
        assert stored["stop_manifest"]["candidates"]["requests"] == [request_id]
    release()
    deadline = time.monotonic() + 8
    while _obligations(gateway) and time.monotonic() < deadline:
        delay = operations.drain_stop_obligations(agent, paths)
        if delay:
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
    assert _obligations(gateway) == []
    for (_, request_id), (_, body) in zip(cases, submitted, strict=True):
        stored = read_json_file(_receipt_path(gateway, body["operation_id"]))
        assert stored["state"] == "completed"
        assert stored["result"]["details"]["convergence"]["proofs"] == _ALL_PROVEN
        assert read_json_file(paths.terminal / f"{request_id}.json")["terminal_response"]["status"] == "cancelled"


@pytest.mark.parametrize("window,finishes_in_time", [
    (None, True), (None, False), (600, True), (600, False), (0, False),
])
def test_lane_observes_only_original_runner_and_frozen_late_window(gateway, monkeypatch, window, finishes_in_time):
    agent, paths, _ = gateway
    monkeypatch.setattr(stop, "_INDEXES", {})
    clock = _Clock()
    monkeypatch.setattr(stop, "time", clock)
    monkeypatch.setattr(operations, "time", clock)
    if window is not None:
        monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", window)
    assert stop.stop_watermark().get("stop_unconfirmed_open") is None
    baseline = stop.stop_watermark().get("stop_late_promotions", 0)
    _, child = _queued_child(gateway)
    manager = agent.subagents
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
        code, body = _stop(gateway, "late-exit")
        assert code == 202 and body["control_state"] == "stop_convergence_pending", body
        operation_id = body["operation_id"]
        receipt_path = _receipt_path(gateway, operation_id)
        manifest = read_json_file(receipt_path)["stop_manifest"]
        assert manifest["runner_refs"] == [["request", child.id, attempt, session["session_id"]]]
        span = manifest["late_proof_window_seconds"]
        assert span == (600 if window is None else window)
        origin = manifest["stop_started_at"]
        # 改当前配置不能延长或缩短已冻结的期限。
        monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0 if span else 600)
        clock.now = origin + stop.STOP_CONVERGENCE_DEADLINE_SECONDS + 1
        operations.drain_stop_obligations(agent, paths)
        row = read_json_file(receipt_path)
        missing = row["result"]["details"]["convergence"]
        assert row["state"] == "physical_exit_unconfirmed" and missing["proofs"]["physical_exit"] is False
        assert any(item["id"] == child.id for item in missing["pending"])
        assert "late_proof_at" not in missing
        assert _obligations(gateway) == ([operation_id] if span else [])
        assert stop.stop_watermark()["stop_unconfirmed_open"] == int(bool(span))
    assert manager.load(child.id).attributes["runner_session"]["ended_at"] > 0
    other = manager.create_run(goal="受理后的后继轮", parent_id="request", root_id="request", depth=1, role="worker")
    new_attempt = manager.lifecycle.prepare_runner_attempt(other.id).runner_active_attempt_id
    with runner_session_lease(RunnerSessionPoolLease(manager, other.id, attempt_id=new_attempt)):
        clock.now = origin + (span - 1 if finishes_in_time else max(stop.STOP_CONVERGENCE_DEADLINE_SECONDS, span) + 1)
        operations.drain_stop_obligations(agent, paths)
        stored = read_json_file(receipt_path)
        proof = stored["result"]["details"]["convergence"]
        assert stored["stop_manifest"]["runner_refs"] == manifest["runner_refs"]
        assert manager.load(other.id).attributes["runner_session"]["status"] == "running"
        assert _obligations(gateway) == [] and stop.stop_watermark()["stop_unconfirmed_open"] == 0
        if finishes_in_time:
            assert stored["state"] == "completed" and proof["proofs"] == _ALL_PROVEN
            assert proof["late_proof_at"] == clock.now
        else:
            assert stored["state"] == "physical_exit_unconfirmed" and "late_proof_at" not in proof
        before = receipt_path.read_bytes()
        clock.now += 3
        operations.drain_stop_obligations(agent, paths)
        code, public = _request(gateway, "GET", f"/control-status/{operation_id}")
        assert code == 200 and public["control_state"] == stored["state"]
        assert public["details"]["convergence"] == proof
        if finishes_in_time:
            assert _stop(gateway, "late-exit")[1]["details"]["convergence"] == proof
        assert receipt_path.read_bytes() == before and not _obligations(gateway)
        assert stop.stop_watermark()["stop_late_promotions"] == baseline + int(finishes_in_time)


@pytest.mark.parametrize("has_frozen_generation", [False, True], ids=["pre-generation-receipt", "same-id-successor"])
def test_late_lane_never_borrows_successor_or_restarts_the_frozen_window(gateway, monkeypatch, has_frozen_generation):
    agent, paths, _ = gateway
    clock = _Clock()
    monkeypatch.setattr(stop, "time", clock)
    monkeypatch.setattr(operations, "time", clock)
    original = _queued(gateway, _thread(gateway), "same-request")
    release = _hold_queued_settlement(monkeypatch)
    code, accepted = _stop(gateway, "stop-original")
    assert code == 202 and read_json_file(original)["cancel_requested"] is True
    op = accepted["operation_id"]
    path = _receipt_path(gateway, op)
    receipt = read_json_file(path)
    manifest = receipt["stop_manifest"]
    assert manifest["stop_request_generations"][original.stem] == ["", 0, "", ""]
    if not has_frozen_generation:
        manifest.pop("stop_request_generations")
        manifest.pop("stop_attempts")
        write_json_file_atomic(path, receipt)
    origin = manifest["stop_started_at"]
    clock.now = origin + stop.STOP_CONVERGENCE_DEADLINE_SECONDS + 1
    operations.drain_stop_obligations(agent, paths)
    assert read_json_file(path)["state"] == "physical_exit_unconfirmed"
    assert _obligations(gateway) == ([op] if has_frozen_generation else [])
    release()
    successor = dict(read_json_file(original), lease_epoch=2, execution_attempt_id="other-generation",
                     cancel_requested=False)
    write_json_file_atomic(original, successor)
    before = original.read_bytes()
    clock.now += 3
    operations.drain_stop_obligations(agent, paths)
    assert not (paths.terminal / original.name).exists()
    snapshot = path.read_bytes()
    # 查询另一个合法格式的 operation_id 不得为当前请求补签、重挂或释放义务。
    unrelated = op[:-1] + ("0" if op[-1] != "0" else "1")
    open_before = _obligations(gateway)
    assert _request(gateway, "GET", f"/control-status/{unrelated}")[0] == 404
    assert _obligations(gateway) == open_before and path.read_bytes() == snapshot
    for _ in range(2):
        code, response = _request(gateway, "GET", f"/control-status/{op}")
        assert code == 200 and response["control_state"] == "physical_exit_unconfirmed"
        assert "late_proof_at" not in response["details"]["convergence"]
        assert original.read_bytes() == before and path.read_bytes() == snapshot
    clock.now = origin + manifest["late_proof_window_seconds"]
    operations.drain_stop_obligations(agent, paths)
    assert original.read_bytes() == before and not _obligations(gateway)


def test_uncommitted_late_proof_keeps_original_window_and_counts_only_once(gateway, monkeypatch):
    agent, paths, _ = gateway
    clock = _Clock()
    monkeypatch.setattr(stop, "time", clock)
    monkeypatch.setattr(operations, "time", clock)
    _queued(gateway, _thread(gateway), "late-io")
    release = _hold_queued_settlement(monkeypatch)
    code, accepted = _stop(gateway, "promotion-eio")
    assert code == 202
    op = accepted["operation_id"]
    path = _receipt_path(gateway, op)
    clock.now = read_json_file(path)["stop_manifest"]["stop_started_at"] + stop.STOP_CONVERGENCE_DEADLINE_SECONDS + 1
    operations.drain_stop_obligations(agent, paths)
    before = path.read_bytes()
    assert read_json_file(path)["state"] == "physical_exit_unconfirmed"
    baseline = stop.stop_watermark()["stop_late_promotions"]
    release()
    original = operations._stop_receipt_write
    attempts = []

    def fail_write(paths, receipt):
        if receipt.operation_id == op and receipt.state == "completed":
            attempts.append(receipt.updated_at)
            raise OSError(errno.EIO, "完成回执暂不可写")
        return original(paths, receipt)

    with monkeypatch.context() as fault:
        fault.setattr(operations, "_stop_receipt_write", fail_write)
        for _ in range(stop._STOP_OBLIGATION_FAILURE_LIMIT_COUNT + 1):
            clock.now += stop._STOP_CHECK_MAX_SECONDS + 1
            operations.drain_stop_obligations(agent, paths)
    assert len(attempts) == stop._STOP_OBLIGATION_FAILURE_LIMIT_COUNT + 1
    assert path.read_bytes() == before and _obligations(gateway) == [op]
    assert stop.stop_watermark()["stop_late_promotions"] == baseline
    clock.now += stop._STOP_CHECK_MAX_SECONDS + 1
    operations.drain_stop_obligations(agent, paths)
    stored = read_json_file(path)
    assert stored["state"] == "completed" and stored["result"]["details"]["convergence"]["late_proof_at"] == clock.now
    assert stop.stop_watermark()["stop_late_promotions"] == baseline + 1 and not _obligations(gateway)


@pytest.mark.parametrize("kind", ["request", "root"])
@pytest.mark.parametrize("hold", ["interrupt", "cleanup"])
def test_same_generation_stop_reports_which_exit_witness_is_outstanding(gateway, monkeypatch, kind, hold):
    from contextlib import ExitStack
    from threading import Event

    from agent_py_agent.agent.concurrency.interrupt import (
        InterruptHandle,
        close_continuation_interrupt,
        continuation_interrupt_scope,
        register_interruptible,
    )
    from agent_py_agent.agent.conversation.control_commands import (
        conversation_request_interrupt_name,
    )
    from agent_py_agent.agent.gateway_parts import control_service, request_worker
    from agent_py_agent.tests.test_gateway_conversation_control import _bind_durable_task
    from agent_py_agent.tests.test_r4_stop_prepared_recovery import _bound_request

    agent, paths, _ = gateway
    if kind == "request":
        claim, repo, run = _bound_request(gateway, _thread(gateway))
        target = claim.request_id
        generation_key = "stop_request_generations"
        generation = {target: [claim.execution_attempt_id, claim.lease_epoch, run["agent_run_id"], run["attempt_id"]]}
        missing = ["physical_exit"]
    else:
        thread, link = _bind_durable_task(agent, "durable-witness-root")
        target = link.task_id
        repo = agent.subagents.runtime_db
        run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=target,
                                       thread_id=thread.thread_id, run_id="root-run", role="main")
        generation_key = "stop_attempts"
        generation = [[thread.thread_id, run["agent_run_id"], run["attempt_id"]]]
        missing = ["physical_exit", "capacity_released"]

    started, release, finished = Event(), Event(), Event()
    original_worker = control_service._run_named_cleanup
    reports = []
    private_marker = "witness-test-private-cleanup-detail"

    def observe_original_cleanup(key, cleanup):
        if key != target:
            return original_worker(key, cleanup)

        def observe_result():
            started.set()
            if hold == "cleanup":
                assert release.wait(20)
            report = cleanup()
            reports.append(report)
            if hold == "cleanup":
                return {**report, "children": {**report["children"], "ok": False, "detail": private_marker}}
            return report

        try:
            return original_worker(key, observe_result)
        finally:
            finished.set()

    monkeypatch.setattr(control_service, "_run_named_cleanup", observe_original_cleanup)
    message_id = "stop-exit-reason"

    def verify_public_reason(reason):
        code, updated = _stop(gateway, message_id)
        assert code == 202 and updated["operation_id"] == op, updated
        before_get = path.read_bytes()
        code, public = _request(gateway, "GET", f"/control-status/{op}")
        assert code == 200 and path.read_bytes() == before_get
        stored = read_json_file(path)
        assert stored["stop_manifest"][generation_key] == generation
        assert target in stored["stop_manifest"]["acted"][kind + "s"]
        expected_proofs = {name: name not in missing for name in _ALL_PROVEN}
        for proof in (updated["details"]["convergence"], public["details"]["convergence"],
                      stored["result"]["details"]["convergence"]):
            assert proof["proofs"] == expected_proofs
            item, = [row for row in proof["pending"] if (row["kind"], row["id"]) == (kind, target)]
            assert item["missing"] == missing and item["reasons"] == [reason]
        assert private_marker not in repr((updated, public)) and private_marker.encode() not in path.read_bytes()

    with ExitStack() as lifetime:
        lifetime.callback(release.set)
        if hold == "interrupt":
            handle = InterruptHandle()
            lifetime.callback(close_continuation_interrupt, handle)
            with continuation_interrupt_scope(handle):
                lifetime.enter_context(register_interruptible(conversation_request_interrupt_name(target)))
        code, accepted = _stop(gateway, message_id)
        assert code == 202 and started.wait(5), accepted
        op = accepted["operation_id"]
        path = _receipt_path(gateway, op)
        if kind == "request":
            request_worker._finish_claimed_gateway_request(paths, claim.path, target,
                {"id": target, "status": "interrupted", "ok": False, "response": "已中断"},
                conversation_store=agent.conversation_store, execution_agent=agent,
                expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch)
            assert (paths.terminal / f"{target}.json").is_file() and not claim.path.exists()
        else:
            assert agent.conversation_store.tasks.load(target).status == "interrupted"
        assert repo.get_attempt(run["attempt_id"])["status"] == "cancelled"
        if hold == "interrupt":
            assert finished.wait(5) and stop.cleanup_confirmed(target)
            verify_public_reason("interrupt_registered")
        else:
            verify_public_reason("resource_cleanup_running")
            release.set()
            assert finished.wait(5) and not stop.cleanup_confirmed(target)
            verify_public_reason("resource_cleanup_unconfirmed")
            # 原清理工位已取回真实报告，修复这条回执的确认后才可重新核证。
            assert len(reports) == 1
            stop.run_tracked_cleanup(target, lambda: reports[0])
            assert stop.cleanup_confirmed(target)
    code, completed = _stop(gateway, message_id)
    assert code == 200 and completed["operation_id"] == op
    assert completed["control_state"] == "completed"
    proof = completed["details"]["convergence"]
    assert proof["proofs"] == _ALL_PROVEN and proof["pending"] == []
    assert read_json_file(path)["stop_manifest"][generation_key] == generation
