"""用确定性交错覆盖 Gateway Worker 的领取责任与派发探测边界。"""
from __future__ import annotations

import errno
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import conversation_actor as actor
from agent_py_agent.agent.gateway_parts import queue_service
from agent_py_agent.agent.gateway_parts import request_worker as worker
from agent_py_agent.agent.gateway_parts.io import (
    GatewayJsonReadReport,
    gateway_turn_transition,
    read_json_file,
    read_json_file_report,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.tests.test_opus60_0b_admission import _ask, _enqueue
from agent_py_agent.tests.test_opus60_0b_admission import admission as admission
from agent_py_agent.tests.test_opus60_0b_admission import gateway as gateway


def _claimed_request(gateway, request_id):
    pending = _enqueue(gateway.paths, _ask(request_id, time.time()))
    claim = claim_request(gateway.paths, pending)
    assert claim is not None
    return claim, pending


def _assert_unsealed(paths, claim):
    assert not read_json_file(paths.terminal / claim.path.name)
    assert not read_json_file(paths.responses / claim.path.name)


@pytest.mark.parametrize("lock_busy", [False, True], ids=["transient-io", "lock-busy"])
def test_worker_retries_transient_first_claim_read(gateway, monkeypatch, lock_busy):
    paths = gateway.paths
    claim, _ = _claimed_request(gateway, "retry-first-read")
    reads = []
    executions = []
    error = BlockingIOError(errno.EAGAIN, "busy") if lock_busy else OSError(errno.EIO, "temporary")
    report = GatewayJsonReadReport(
        {}, {"reason": str(error)}, lock_busy=lock_busy, transient=not lock_busy, source_error=error,
    )

    def read(path, **kwargs):
        if path == claim.path and kwargs.get("context") == "gateway.worker.request.read":
            reads.append(path)
            if len(reads) == 1:
                return report
        return read_json_file_report(path, **kwargs)

    def execute(context, _paths, _timing, expected):
        executions.append((context.request_id, *expected))
        return True

    monkeypatch.setattr(worker, "read_json_file_report", read)
    monkeypatch.setattr(worker, "_execute_claimed_gateway_request", execute)

    worker._process_claimed_gateway_request_path(gateway.agent, paths, claim.path, "worker", claim=claim)

    _assert_unsealed(paths, claim)
    assert len(reads) >= 2
    assert executions == [(claim.request_id, claim.execution_attempt_id, claim.lease_epoch)]


@pytest.mark.parametrize("raw", [b"{truncated", b"{}"], ids=["invalid-json", "empty-object"])
def test_queue_closes_permanent_unclaimed_bad_source_inside_original_boundary(gateway, raw):
    paths = gateway.paths
    pending = paths.inbox / "malformed-pending.json"
    pending.write_bytes(raw)

    assert claim_request(paths, pending) is None

    assert not pending.exists()
    assert not (paths.processing / pending.name).exists()
    terminal = read_json_file(paths.terminal / pending.name)
    assert terminal["terminal_response"]["error_code"] == "GATEWAY_REQUEST_LOAD_ERROR"
    assert read_json_file(paths.responses / pending.name)["status"] == "failed"


def test_transient_queue_read_keeps_unclaimed_original(gateway, monkeypatch):
    paths = gateway.paths
    original = _ask("unclaimed-transient", time.time())
    pending = _enqueue(paths, original)
    transient = GatewayJsonReadReport({}, {"reason": "temporary read"}, transient=True)

    def read(path, **kwargs):
        if path == pending and kwargs.get("context") == "gateway.claim.request.read":
            return transient
        return read_json_file_report(path, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(queue_service, "read_json_file_report", read)
        assert claim_request(paths, pending) is None
    assert read_json_file(pending) == original
    assert not (paths.processing / pending.name).exists()
    assert not (paths.terminal / pending.name).exists()
    assert claim_request(paths, pending) is not None


def test_worker_seals_permanent_corruption_of_exact_claimed_inode(gateway, monkeypatch):
    paths = gateway.paths
    claim, _ = _claimed_request(gateway, "corrupt-original-claim")
    if not hasattr(claim.path.lstat(), "st_birthtime"):
        pytest.skip("filesystem has no inode birth witness for in-place corruption")
    claim.path.write_bytes(b"{corrupted in place")
    assert queue_service.claimed_file_identity(claim.path) == claim.source_identity
    monkeypatch.setattr(worker, "_execute_claimed_gateway_request", lambda *_: pytest.fail("corrupt claim executed"))

    assert worker._process_claimed_gateway_request_path(gateway.agent, paths, claim.path, "worker", claim=claim)

    assert not claim.path.exists()
    terminal = read_json_file(paths.terminal / claim.path.name)
    assert terminal["execution_attempt_id"] == claim.execution_attempt_id
    assert terminal["lease_epoch"] == claim.lease_epoch
    assert terminal["terminal_response"]["error_code"] == "GATEWAY_REQUEST_LOAD_ERROR"


def test_late_first_read_failure_cannot_seal_replacement_claim(gateway, monkeypatch):
    paths = gateway.paths
    claim, _ = _claimed_request(gateway, "replacement-claim")
    replacement = {
        **read_json_file(claim.path),
        "execution_attempt_id": "replacement-attempt",
        "lease_epoch": claim.lease_epoch + 1,
    }
    original_read_failed = False

    def read(path, **kwargs):
        nonlocal original_read_failed
        if path == claim.path and kwargs.get("context") == "gateway.worker.request.read" and not original_read_failed:
            original_read_failed = True
            with gateway_turn_transition(paths, claim.request_id):
                write_json_file_atomic(claim.path, replacement)
            return GatewayJsonReadReport({}, {"reason": "invalid JSON in the original claim"})
        return read_json_file_report(path, **kwargs)

    monkeypatch.setattr(worker, "read_json_file_report", read)
    monkeypatch.setattr(
        worker, "_execute_claimed_gateway_request", lambda *_: pytest.fail("old worker executed a new claim"),
    )

    worker._process_claimed_gateway_request_path(gateway.agent, paths, claim.path, "old-worker", claim=claim)

    assert original_read_failed
    _assert_unsealed(paths, claim)
    assert read_json_file(claim.path) == replacement


@pytest.mark.parametrize("stage", ["admit", "check"])
def test_worker_recovers_exact_claim_after_actor_lock_contention(gateway, monkeypatch, stage):
    paths = gateway.paths
    claim, pending = _claimed_request(gateway, "actor-contention")
    monkeypatch.setattr(gateway.agent.config, "conversation_actor_workers", 1)
    scheduler = worker.gateway_conversation_scheduler(paths, gateway.agent)
    assert scheduler is not None
    sequencer = scheduler.sequencer
    executions = []
    busy = []

    if stage == "admit":
        original_decide = sequencer.decide

        def decide(message):
            if not busy:
                with sequencer._lock:
                    result = original_decide(message)
                assert result.action == "retry"
                busy.append(True)
                return result
            return original_decide(message)

        monkeypatch.setattr(sequencer, "decide", decide)
    else:
        check_method = "check_currency" if hasattr(sequencer, "check_currency") else "check_still_current"
        original_check = getattr(sequencer, check_method)

        def check(*args, **kwargs):
            if not busy:
                busy.append(True)
                with sequencer._lock:
                    return original_check(*args, **kwargs)
            return original_check(*args, **kwargs)

        monkeypatch.setattr(sequencer, check_method, check)

    def execute(context, _paths, _timing, expected):
        executions.append((context.request_id, *expected))
        return True

    monkeypatch.setattr(worker, "_execute_claimed_gateway_request", execute)
    try:
        worker._process_claimed_gateway_request_path(gateway.agent, paths, claim.path, "worker", claim=claim)
        _assert_unsealed(paths, claim)
        assert busy == [True]
        if executions:
            assert executions == [(claim.request_id, claim.execution_attempt_id, claim.lease_epoch)]
        else:
            assert not claim.path.exists()
            queued = read_json_file(pending)
            assert queued["id"] == claim.request_id and queued["status"] == "pending"
            assert queued["lease_epoch"] == claim.lease_epoch
    finally:
        scheduler.close(wait=True)


def test_worker_requeue_settlement_keeps_queued_stop_order(gateway, monkeypatch):
    paths = gateway.paths
    claim, pending = _claimed_request(gateway, "actor-requeued-stop")
    payload = read_json_file(claim.path)
    monkeypatch.setattr(gateway.agent.config, "conversation_actor_workers", 1)
    scheduler = worker.gateway_conversation_scheduler(paths, gateway.agent)
    assert scheduler is not None
    sequencer = scheduler.sequencer
    owner = worker.request_user_key(payload)
    key = worker.request_conversation_key(payload) or claim.request_id
    target = (claim.request_id, claim.execution_attempt_id, 0)
    assert sequencer.decide(actor.Admit(owner, key, *target)).action == "admit"

    allow_drain = threading.Event()
    delivered = []
    stop_results = []
    take_decision = sequencer.take_decision
    requeue = worker.recovery.requeue_current_processing_request

    def wait_before_draining(*args, **kwargs):
        assert allow_drain.wait(timeout=5)
        return take_decision(*args, **kwargs)

    def queue_stop_after_requeue(*args, **kwargs):
        assert requeue(*args, **kwargs)
        stop_results.append(scheduler.post(actor.Stop(owner, key, *target),
                                           handler=lambda _, decision: delivered.append(decision.action)))
        return True

    monkeypatch.setattr(sequencer, "take_decision", wait_before_draining)
    monkeypatch.setattr(worker.recovery, "requeue_current_processing_request", queue_stop_after_requeue)
    try:
        requeue_steps = worker._requeue_actor_deferred(paths, claim, payload, target, iter(()))
        with pytest.raises(StopIteration) as result:
            next(requeue_steps)
        assert result.value.value is True
        assert read_json_file(pending)["status"] == "pending"
        allow_drain.set()
        assert stop_results[0].result(timeout=5).action == "stop"
        assert delivered == ["stop"]
    finally:
        allow_drain.set()
        scheduler.close(wait=True)


def test_dispatch_submits_before_probing_pins_outside_current_page(gateway, admission, monkeypatch):
    paths = gateway.paths
    _enqueue(paths, _ask("ready", time.time()))
    admission.pin_conversation("other-conversation", worker.ConversationPin("cold-request"))
    probes = []
    submitted = []
    original_probe = Path.lstat
    original_exists = worker.gateway_record_exists

    def probe(path, *args, **kwargs):
        if path.name == "cold-request.json" and path.parent in {paths.inbox, paths.processing}:
            probes.append(bool(submitted))
        return original_probe(path, *args, **kwargs)

    def probe_exists(path, *args, **kwargs):
        if path.name == "cold-request.json" and path.parent in {paths.inbox, paths.processing}:
            probes.append(bool(submitted))
        return original_exists(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", probe)
    monkeypatch.setattr(worker, "gateway_record_exists", probe_exists)
    assert worker.dispatch_pending_requests(
        paths, worker.AdmissionLimits(1, 1), lambda claim, *_: submitted.append(claim.request_id),
    ) == 1
    assert submitted == ["ready"]
    assert all(probes)


def test_pin_maintenance_is_bounded_and_preserves_live_and_replaced_pins(gateway, admission, monkeypatch):
    paths = gateway.paths
    live, _ = _claimed_request(gateway, "live")
    replacement = worker.ConversationPin("renewed", 2, execution_attempt_id="new-attempt")
    pins = {
        "live-conversation": worker.ConversationPin(live.request_id, live.lease_epoch),
        "stale-conversation": worker.ConversationPin("missing"),
        "renewed-conversation": worker.ConversationPin("renewed", 1, execution_attempt_id="old-attempt"),
    }
    for key, pin in pins.items():
        admission.pin_conversation(key, pin)

    original_probe = Path.lstat
    original_exists = worker.gateway_record_exists
    original_transition = worker.try_gateway_turn_transition
    probes = set()

    def probe(path, *args, **kwargs):
        if path.parent in {paths.inbox, paths.processing} and path.suffix == ".json":
            probes.add(path.stem)
        return original_probe(path, *args, **kwargs)

    def probe_exists(path, *args, **kwargs):
        if path.parent in {paths.inbox, paths.processing} and path.suffix == ".json":
            probes.add(path.stem)
        return original_exists(path, *args, **kwargs)

    @contextmanager
    def transition(paths, request_id):
        with original_transition(paths, request_id) as acquired:
            if request_id == replacement.request_id:
                assert acquired
                admission.pin_conversation("renewed-conversation", replacement)
            yield acquired

    monkeypatch.setattr(Path, "lstat", probe)
    monkeypatch.setattr(worker, "gateway_record_exists", probe_exists)
    monkeypatch.setattr(worker, "try_gateway_turn_transition", transition)
    limits = worker.AdmissionLimits(1, 1, pin_maintenance_entries=1, pin_maintenance_ms=1000)
    visited = set()
    for _ in pins:
        probes.clear()
        worker._maintain_conversation_pins(paths, limits, None)
        assert len(probes) == 1
        visited.update(probes)

    assert visited == {"live", "missing", "renewed"}
    assert admission.conversation_pins() == {
        "live-conversation": pins["live-conversation"],
        "renewed-conversation": replacement,
    }


@pytest.mark.parametrize("deferred", [False, True])
def test_resident_claim_and_history_read_do_not_probe_unrelated_pin_before_handoff(
    gateway, admission, monkeypatch, deferred,
):
    """用原认领和移交路径，分别在当前拍执行或让工位下一拍再归还。"""
    from contextlib import nullcontext
    from types import SimpleNamespace

    paths = gateway.paths
    _enqueue(paths, _ask("ready", time.time()))
    gate = worker.GatewayInboxScanGate()
    limits = worker.AdmissionLimits(1, 1, pin_maintenance_ms=1000)
    admission.pin_conversation("unrelated", worker.ConversationPin("cold"))
    submitted, probes, work, results = [], [], [], []
    original = Path.lstat
    original_exists = worker.gateway_record_exists

    def probe(path, *args, **kwargs):
        if path.name == "cold.json" and path.parent in (paths.inbox, paths.processing):
            probes.append(tuple(submitted))
        return original(path, *args, **kwargs)

    def probe_exists(path, *args, **kwargs):
        if path.name == "cold.json" and path.parent in (paths.inbox, paths.processing):
            probes.append(tuple(submitted))
        return original_exists(path, *args, **kwargs)

    def enqueue_claim(run, item):
        work.append((run, item))
        return SimpleNamespace(done=lambda: bool(results), result=lambda: results[0],
                               add_done_callback=lambda callback: None)

    monkeypatch.setattr(Path, "lstat", probe)
    monkeypatch.setattr(worker, "gateway_record_exists", probe_exists)
    gate.claims = worker.GatewayClaimContinuations(
        SimpleNamespace(saturated=lambda: not deferred, submit=enqueue_claim),
        1, nullcontext(), lambda: 0, gate._fairness, ready_executor=SimpleNamespace(saturated=lambda: True),
        poll_seconds=1,
    )

    def poll():
        return worker.dispatch_pending_requests(
            paths, limits, lambda claim, *_: submitted.append(claim.request_id), scan_gate=gate,
        )

    # 历史唤醒补页只复查候选，不替真正的认领消耗清理机会。
    assert worker._history_ready_rows(paths, limits, gate, {}) == []
    assert not probes and not submitted
    if deferred:
        assert poll() == 0
        assert not probes and not submitted
        (run, item), = work
        results.append(run(item))
    assert poll() == 1
    assert submitted == ["ready"]
    assert probes and all(seen == ("ready",) for seen in probes)
    assert "unrelated" not in admission.conversation_pins()


def test_pin_upkeep_waits_during_hold_then_runs_on_empty_resident_page(gateway, admission):
    from contextlib import nullcontext
    from types import SimpleNamespace

    paths = gateway.paths
    gate = worker.GatewayInboxScanGate()
    inline = SimpleNamespace(saturated=lambda: True)
    gate.claims = worker.GatewayClaimContinuations(
        inline, 1, nullcontext(), lambda: 0, gate._fairness, ready_executor=inline, poll_seconds=1,
    )
    admission.pin_conversation("unrelated", worker.ConversationPin("cold"))
    limits = worker.AdmissionLimits(1, 1, pin_maintenance_ms=1000)

    def unused(*args):
        pytest.fail("空页不应认领任何请求")

    assert worker.dispatch_pending_requests(paths, limits, unused, gate, hold_reason="gateway_safe_restart") == 0
    assert "unrelated" in admission.conversation_pins()
    assert worker.dispatch_pending_requests(paths, limits, unused, gate) == 0
    assert "unrelated" not in admission.conversation_pins()
