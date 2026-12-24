"""0b 内存准入的代次、快照和恢复排位回归。"""

import time
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.models import AgentRunResult
from agent_py_agent.agent.gateway_parts import input_delivery_service, queued_steer_expiry, recovery
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import request_worker as rw
from agent_py_agent.agent.gateway_parts.io import (
    gateway_turn_transition,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield
from agent_py_agent.tests import test_opus60_0b_admission as fixtures
from agent_py_agent.tests.gateway_pending_samples import pending_samples
from agent_py_agent.tests.test_opus60_0b_admission import (
    _ask,
    _dispatch,
    _enqueue,
    _Executor,
)

admission = fixtures.admission
clock = fixtures.clock


def test_exact_pin_identity_fences_stale_snapshots_and_completions(admission, clock):
    initial = _ask("A", clock.now, execution_attempt_id="attempt-1", lease_epoch=1)
    key = rw.request_conversation_key(initial)
    rw.pin_gateway_conversation(initial, "A")

    current = dict(initial, execution_attempt_id="attempt-2", lease_epoch=2)
    rw.pin_gateway_conversation(current, "A")
    rw.pin_gateway_conversation(initial, "A")  # 晚到的登记同样不得覆盖新代。
    assert admission.conversation_pins()[key] == rw.ConversationPin("A", 2, "", "attempt-2")

    limits = dict(user_key="owner-a", user_limit=1, global_limit=1, conversation_key=key, request_id="A")
    assert admission.try_acquire_report(**limits, execution_attempt_id="attempt-1", lease_epoch=2) == "conversation_pinned"
    assert admission.try_acquire_report(**limits, execution_attempt_id="attempt-2", lease_epoch=3) == "conversation_pinned"
    assert not rw.release_gateway_conversation_pin(initial, "A")
    assert not rw.release_gateway_conversation_pin(current, "A", expected_attempt_id="", expected_lease_epoch=0)

    pending = {key: value for key, value in current.items() if key != "execution_attempt_id"}
    pending["active_turn_recovery"] = {
        "schema_version": "gateway_active_turn_recovery.v1",
        "request_id": "other",
        "dead_execution_attempt_id": "attempt-2",
    }
    assert not rw.release_gateway_conversation_pin(pending, "A")
    pending["active_turn_recovery"]["request_id"] = "A"
    assert admission.try_acquire_report(**limits, **rw.gateway_conversation_execution_identity(pending)) == ""
    admission.release("owner-a", conversation_key=key)
    assert rw.release_gateway_conversation_pin(pending, "A")
    assert admission.snapshot()["total"] == 0


def test_admission_rechecks_authoritative_record_before_claim(tmp_path, admission, clock, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    candidate = _enqueue(paths, _ask("A", clock.now - 3))
    _enqueue(paths, _ask("B", clock.now - 2, owner="owner-b"))
    executor = _Executor()
    original = queued_steer_expiry.queued_steer_pre_acquire

    def replace_attempt_after_scan(paths_, payload):
        if payload["id"] == "A" and "active_turn_recovery" not in payload:
            with gateway_turn_transition(paths_, "A"):
                latest = read_json_file(candidate)
                latest["active_turn_recovery"] = {
                    "schema_version": "gateway_active_turn_recovery.v1", "request_id": "A",
                    "dead_execution_attempt_id": "replacement",
                }
                latest["lease_epoch"] = 1
                write_json_file_atomic(candidate, latest)
        return original(paths_, payload)

    monkeypatch.setattr(queued_steer_expiry, "queued_steer_pre_acquire", replace_attempt_after_scan)
    assert _dispatch(paths, executor) == 1
    assert list(executor.claims) == ["B"]
    assert candidate.exists() and not (paths.processing / candidate.name).exists()
    assert admission.snapshot()["per_user"] == {"owner-b": 1}
    assert _dispatch(paths, executor) == 1
    assert executor.latest("A").lease_epoch == 2


def test_due_recovery_keeps_age_across_requeue(monkeypatch, tmp_path, clock):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    original = _ask("A", clock.now - 100, execution_attempt_id="attempt-1")
    monkeypatch.setattr(recovery, "time", SimpleNamespace(time=clock.time))
    first = recovery._provider_transient_requeued_payload(
        original, "A", "attempt-1", recovery.ProviderTransientResume(1, "PROVIDER_TRANSIENT", None),
    )
    due = first["not_before_at"]

    clock.now = due + 1
    second = recovery._provider_transient_requeued_payload(
        first, "A", "attempt-2", recovery.ProviderTransientResume(2, "PROVIDER_TRANSIENT", None),
    )
    assert second["active_turn_recovery"]["first_eligible_at"] == due
    _enqueue(paths, second)
    _enqueue(paths, _ask("B", clock.now, owner="owner-b"))

    def order():
        requests = pending_samples(paths)
        return [request.path.stem for request in rw._fair_dispatch_order(requests, {}, clock.now)]

    assert order() == ["B", "A"]
    clock.now = second["not_before_at"]
    assert order() == ["A", "B"]


def test_recovery_waiting_for_another_pin_cannot_spend_its_owners_share(tmp_path, clock):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    now = clock.now
    blocked = fixtures._recovery("blocked", now - 200, now, owner="owner-a")
    eligible = fixtures._recovery("eligible", now - 100, now, owner="owner-a")
    eligible["conversation"]["channel_conversation_id"] = "unrelated"
    fresh = _ask("fresh", now - 10, owner="owner-a", session="fresh-session")
    for payload in (blocked, eligible, fresh):
        _enqueue(paths, payload)
    order = rw._fair_dispatch_order(
        pending_samples(paths),
        {rw.request_conversation_key(blocked): rw.ConversationPin("holder")},
        now,
    )
    assert [request.path.stem for request in order] == ["eligible", "fresh", "blocked"]


@pytest.mark.parametrize("held_record", ["pending", "target_terminal", "prepared_receipt"])
def test_expiry_recheck_defers_held_record_under_turn_lock(tmp_path, held_record):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    scope = {"owner_id": "local/main", REQUEST_OWNER_KEY: asdict(OwnerIdentity.local_main())}
    candidate = _ask("steer", time.time(), metadata={"expected_turn_id": "target"}, **scope)
    pending = _enqueue(paths, candidate)
    terminal = paths.terminal / "target.json"
    if held_record == "pending":
        held = pending
    elif held_record == "target_terminal":
        held = terminal
        target = _ask("target", time.time(), **scope)
        envelope = recovery._terminal_gateway_request_payload("target", target, {"id": "target", "status": "done", "ok": True})
        write_json_file_atomic(held, envelope)
    else:
        held = input_delivery_service.gateway_input_receipt_path(paths, "steer")
        write_json_file_atomic(held, {"id": "steer"})

    thread, release = fixtures._hold_lock(gateway_io._locked_json_path(held))
    try:
        started = time.monotonic()
        with gateway_turn_transition(paths, "steer"):
            if held_record == "target_terminal":
                # 已持久封口的快照可在锁外核对，正常结束的原回合也不会使插话过期。
                assert queued_steer_expiry.expire_queued_steer_locked(
                    paths, pending, candidate, retain_inbox=True, blocking=False,
                ) is None
            else:
                with pytest.raises(BlockingIOError):
                    queued_steer_expiry.expire_queued_steer_locked(
                        paths, pending, candidate, retain_inbox=True, blocking=False,
                    )
        assert time.monotonic() - started < 1
        assert pending.exists() and not (paths.terminal / pending.name).exists()
    finally:
        release.set()
        thread.join(5)


gateway = fixtures.gateway


def test_resumed_request_delivers_one_effect_through_worker_entry(gateway, admission, clock, monkeypatch):
    paths = gateway.paths
    executor = _Executor()
    _initial_claim, due = fixtures._w50_requeued_a(gateway, executor, clock)
    clock.now += 0.031
    _enqueue(paths, _ask("B", clock.now))
    assert _dispatch(paths, executor) == 0
    assert admission.snapshot()["total"] == 0

    effects = []
    def record_effect(prompt, **kwargs):
        effects.append(prompt)
        return AgentRunResult(
            prompt=prompt, response=f"effect {prompt}", backend="echo", used_memories=0, tool_rounds=0,
        )

    monkeypatch.setattr(gateway.agent, "run", record_effect)

    def execute(request_id):
        claim = executor.latest(request_id)
        assert rw._process_claimed_gateway_request_path(
            gateway.agent, paths, claim.path, "worker-test", claim=claim,
        )
        executor.finish(request_id)
        terminal = read_json_file(paths.terminal / claim.path.name)["terminal_response"]
        assert terminal["status"] == "done", terminal
        assert terminal["response"] == f"effect prompt {request_id}"

    clock.now = due + 0.1
    assert _dispatch(paths, executor) == 1
    execute("A")
    assert _dispatch(paths, executor) == 1
    execute("B")
    assert effects == ["prompt A", "prompt B"]
    assert gateway.store.claims.load(gateway.thread_id)["status"] == "finished"
    assert not _dispatch(paths, executor)
    assert admission.snapshot()["total"] == 0
