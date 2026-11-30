"""排队取消与控制查询的原请求代次、终态和忙锁合同。"""
from __future__ import annotations

import threading
import time

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    _stop_requeued_exact_turn,
)
from agent_py_agent.agent.gateway_parts.execution_target import GatewayExecutionTarget
from agent_py_agent.agent.gateway_parts.io import (
    GatewayLockDeadlineExpired,
    gateway_request_deadline_scope,
    gateway_turn_transition,
    locked_file_transition,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.queue_service import settle_pending_stop_locked
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_gateway_request_runtime_errors import _make_agent

_REQUEST = "gwreq-msg-requeued"
_CONVERSATION = {"channel": "tui", "channel_conversation_id": "conv", "canonical_user_id": "owner"}


@pytest.fixture
def lane(tmp_path, monkeypatch):
    agent, paths = _make_agent(tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create(_CONVERSATION)
    admission = request_worker.GatewayAdmission()
    monkeypatch.setattr(request_worker, "admission", admission)
    return agent, store, thread.thread_id, paths, admission


def _identity(attempt, epoch):
    return {"execution_attempt_id": attempt, "lease_epoch": epoch}


def _enqueue(paths, thread_id, attempt="old", epoch=1):
    payload = {
        "id": _REQUEST, "kind": "ask", "prompt": "payload",
        "user_id": "owner", "status": "pending", "priority": "recovery",
        "conversation": _CONVERSATION, "lease_epoch": epoch, "created_at": time.time(),
        "active_turn_recovery": {
            "schema_version": "gateway_active_turn_recovery.v1", "request_id": _REQUEST,
            "dead_execution_attempt_id": attempt, "cause": "processing_lease_expired",
        },
        "conversation_claim": {
            "schema_version": "gateway_conversation_claim.v1", "request_id": _REQUEST,
            "thread_id": thread_id, "task_id": f"gateway:{_REQUEST}",
        },
    }
    path = paths.inbox / f"{_REQUEST}.json"
    write_json_file_atomic(path, payload)
    return path, payload


def _claim(store, thread_id, attempt, epoch):
    return store.claims.acquire({
        "thread_id": thread_id, "task_id": f"gateway:{_REQUEST}",
        "recover_same_task_only": True,
        "gateway_execution_identity": _identity(attempt, epoch),
    })


def _scope(thread_id, claim_id, attempt):
    target = GatewayExecutionTarget(thread_id, "request", _REQUEST, claim_id, attempt)
    return GatewayControlScope(
        "owner", "tui", "conv", {"expected_turn_id": _REQUEST, "expected_execution": target.to_dict()},
    )


def test_queued_stop_closes_old_claim_and_pin_before_success(lane):
    _, store, thread_id, paths, admission = lane
    path, payload = _enqueue(paths, thread_id)
    old_claim = _claim(store, thread_id, "old", 1)
    request_worker.pin_gateway_conversation(payload, _REQUEST, thread_id=thread_id)

    result = _stop_requeued_exact_turn(paths, _scope(thread_id, old_claim["claim_id"], "old"),
                                       conversation_store=store)
    assert result is not None and result.ok
    assert not path.exists()
    terminal = read_json_file(paths.terminal / path.name)
    assert terminal["status"] == "cancelled"
    assert terminal["terminal_response"]["error_code"] == "CANCELLED"
    current = store.claims.load(thread_id)
    assert (current["claim_id"], current["status"]) == (old_claim["claim_id"], "cancelled")
    assert not admission.conversation_pins()
    assert store.claims.acquire({"thread_id": thread_id, "task_id": "successor"})["task_id"] == "successor"


@pytest.mark.parametrize("new_attempt,new_epoch", [("new", 2), ("old", 2), ("new", 1)])
def test_late_old_generation_cleanup_keeps_replacement_claim_and_pin(lane, new_attempt, new_epoch):
    _, store, thread_id, paths, admission = lane
    path, old = _enqueue(paths, thread_id)
    original_claim = _claim(store, thread_id, "old", 1)
    assert original_claim is not None
    started, proceed = threading.Event(), threading.Event()
    late = []

    def finish_previous():
        started.set()
        if not proceed.wait(5):
            return
        with gateway_turn_transition(paths, _REQUEST):
            late.append(store.claims.finish({
                "thread_id": thread_id, "expected_task_id": f"gateway:{_REQUEST}",
                "expected_gateway_execution_identity": _identity("old", 1),
                "recover_same_task_only": True, "status": "cancelled",
            }))
            late.append(request_worker.release_gateway_conversation_pin(old, _REQUEST))

    worker = threading.Thread(target=finish_previous)
    worker.start()
    try:
        assert started.wait(5)
        with gateway_turn_transition(paths, _REQUEST):
            # 原权威先独立结清，再交付后继；旧回调仅是延迟到达的重复清理。
            closed = store.claims.finish({
                "thread_id": thread_id, "claim_id": original_claim["claim_id"], "status": "finished",
            })
            assert closed is not None and closed["status"] == "finished"
            _enqueue(paths, thread_id, new_attempt, new_epoch)
            replacement = _claim(store, thread_id, new_attempt, new_epoch)
            assert replacement is not None and replacement["claim_id"] != original_claim["claim_id"]
            request_worker.pin_gateway_conversation(
                read_json_file(path), _REQUEST, thread_id=thread_id,
            )
        pins = admission.conversation_pins()
        assert len(pins) == 1
        pin = next(iter(pins.values()))
        assert (pin.execution_attempt_id, pin.lease_epoch) == (new_attempt, new_epoch)
    finally:
        proceed.set()
        worker.join(5)
    assert not worker.is_alive()
    assert late == [None, False]
    assert store.claims.load(thread_id)["claim_id"] == replacement["claim_id"]
    assert store.claims.load(thread_id)["status"] == "running"
    assert admission.conversation_pins() == pins


def test_bound_pending_stop_requires_owner_store_before_archive(lane):
    _, store, thread_id, paths, admission = lane
    path, payload = _enqueue(paths, thread_id)
    payload.update(cancel_requested=True, turn_phase="closing")
    write_json_file_atomic(path, payload)
    _claim(store, thread_id, "old", 1)
    request_worker.pin_gateway_conversation(payload, _REQUEST, thread_id=thread_id)
    with gateway_turn_transition(paths, _REQUEST):
        assert not settle_pending_stop_locked(paths, path, payload)
    assert path.exists()
    assert not (paths.terminal / path.name).exists()
    assert store.claims.load(thread_id)["status"] == "running"
    assert admission.conversation_pins()


def test_control_receipt_lock_contention_keeps_busy_distinct_from_corruption(lane):
    _, _, _, paths, _ = lane
    operation_id = "gwctl-msg-" + "a" * 32
    path = operations.gateway_control_operation_path(paths, operation_id)
    write_json_file_atomic(path, {"broken": True})
    held, release = threading.Event(), threading.Event()

    def hold_receipt():
        with locked_file_transition(path):
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold_receipt)
    holder.start()
    try:
        assert held.wait(5)
        with gateway_request_deadline_scope(0.03), pytest.raises(GatewayLockDeadlineExpired) as err:
            operations.read_gateway_control_operation(paths, operation_id)
        assert err.value.effect_outcome == "not_started"
        assert err.value.error_code == "GATEWAY_LOCK_BUSY"
        assert "operation_id" in str(err.value)
    finally:
        release.set()
        holder.join(5)
    assert not holder.is_alive()
    with pytest.raises(DataCorruptionError):
        operations.read_gateway_control_operation(paths, operation_id)
    assert operations.read_gateway_control_operation(paths, "gwctl-msg-" + "b" * 32) is None


@pytest.mark.parametrize("resume", ["projector", "exact_stop"])
def test_interrupted_queued_stop_resumes_from_terminal_after_restart(lane, monkeypatch, resume):
    from agent_py_agent.agent.gateway_parts import recovery
    from agent_py_agent.agent.gateway_parts.queue_service import QueuedStopCleanupPending

    agent, store, thread_id, paths, admission = lane
    path, payload = _enqueue(paths, thread_id)
    old_claim = _claim(store, thread_id, "old", 1)
    scope = _scope(thread_id, old_claim["claim_id"], "old")
    request_worker.pin_gateway_conversation(payload, _REQUEST, thread_id=thread_id)

    def interrupted(*args, **kwargs):
        raise OSError("simulated claim storage failure")

    with monkeypatch.context() as injection:
        injection.setattr(recovery, "_finish_gateway_conversation_claim", interrupted)
        with pytest.raises(QueuedStopCleanupPending, match="排队取消已提交"):
            _stop_requeued_exact_turn(paths, scope, conversation_store=store)

    assert not path.exists()
    original = read_json_file(paths.terminal / path.name)
    assert original["terminal_response"]["cancel_stage"] == "queued"
    assert store.claims.load(thread_id)["status"] == "running"
    assert admission.conversation_pins()

    # 重新建立进程内准入表。重试从持久终态取原请求身份，只补交 claim 清退。
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    if resume == "projector":
        assert recovery.repair_gateway_terminal_projections(paths, agent=agent, full_scan=True) == (1, [])
    else:
        result = _stop_requeued_exact_turn(paths, scope, conversation_store=store)
        assert result is not None and result.ok
    assert read_json_file(paths.terminal / path.name) == original
    assert store.claims.load(thread_id)["status"] == "cancelled"
    assert store.claims.acquire({"thread_id": thread_id, "task_id": "successor"}) is not None
