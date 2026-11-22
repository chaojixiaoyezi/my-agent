"""Gateway 认领、执行与持久准备期之间的同请求协议。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.errors import ProviderTransientError
from agent_py_agent.agent.backends.provider_backoff import current_provider_retry_scope
from agent_py_agent.agent.backends.request_scope import provider_request_deadline
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import (
    recovery,
    request_binding,
    request_execution,
    request_timeline,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_context import GatewayAskRunContext


@pytest.fixture
def gateway(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    ensure_gateway_folders(paths)
    return paths


def _enqueue(gateway, request_id, **metadata):
    path = gateway.inbox / f"{request_id}.json"
    write_json_file_atomic(path, {
        "id": request_id, "kind": "ask", "status": "pending",
        "prompt": "测试会话", "created_at": time.time() - 100, **metadata,
    })
    return path


def test_reclaimed_attempt_timeline_rejects_old_stamps(gateway):
    request_id = "gwreq-timing-reclaim"
    inbox = _enqueue(gateway, request_id)
    first = claim_request(gateway, inbox)
    one = read_json_file(first.path)
    accepted = one["created_at"]
    assert one["first_claimed_at"] == one["lease_started_at"]
    request_timeline.stamp(request_id, "admitted", one["lease_started_at"], attempt_id=first.execution_attempt_id)
    transition = request_binding.GatewayActiveTurnTransition(first.path, request_id, first.execution_attempt_id)
    assert recovery.requeue_current_processing_request(
        gateway, first, transition, not_before_at=time.time() + 0.01, preserve_priority=True)
    pending = read_json_file(inbox)
    pending["not_before_at"] = time.time() - 0.001
    write_json_file_atomic(inbox, pending)
    second = claim_request(gateway, inbox)
    two = read_json_file(second.path)
    assert two["first_claimed_at"] == one["lease_started_at"]
    assert second.lease_epoch == first.lease_epoch + 1
    assert two["attempt_ready_at"] > accepted
    current_claim = two["lease_started_at"]
    request_timeline.stamp(request_id, "admitted", accepted, attempt_id=first.execution_attempt_id)
    request_timeline.stamp(request_id, "admitted", current_claim + 0.25, attempt_id=second.execution_attempt_id)
    trace = request_timeline.complete(request_id, at=current_claim + 1)
    assert trace["claimed_to_admitted_s"] == 0.25
    assert trace["execution_attempt_id"] == second.execution_attempt_id
    assert trace["first_claim_wait_s"] == pytest.approx(one["lease_started_at"] - accepted, abs=0.001)
    assert trace["attempt_ready_to_claimed_s"] == pytest.approx(current_claim - two["attempt_ready_at"], abs=0.001)
    assert trace["request_age_at_claim_s"] >= trace["first_claim_wait_s"]
    timing = request_binding.record_gateway_request_stage(second.path, two, "dispatched_at", at=current_claim + 0.1)
    assert timing["queue_wait_ms"] == pytest.approx((current_claim - two["attempt_ready_at"]) * 1000)
    assert timing["attempt_claim_to_dispatch_ms"] == pytest.approx(100, abs=0.001)


@pytest.mark.parametrize("legacy", [False, True])
def test_gateway_provider_success_clears_old_persisted_budget_before_next_call(gateway, monkeypatch, legacy):
    request_id = "gwreq-provider-episode"
    now = time.time()
    old = {
        "schema_version": "gateway_active_turn_recovery.v1", "request_id": request_id,
        "cause": "provider_transient_resume", "dead_execution_attempt_id": "old-transport",
        "provider_resume_count": 2, "provider_first_failed_at": now - 100,
        "provider_retry_deadline_at": now + 30,
        "provider_pin_execution": {"execution_attempt_id": "old-transport", "lease_epoch": 1},
    }
    if not legacy:
        old.update(provider_logical_call_id="failed-call", provider_episode_generation=4)
    claim = claim_request(gateway, _enqueue(gateway, request_id, active_turn_recovery=old, lease_epoch=1))
    request = read_json_file(claim.path)
    agent = SimpleNamespace(config=SimpleNamespace(provider_transient_turn_resume_max_count=2))
    response = {"kind": "ask", "ok": False, "error_code": "PROVIDER_UNAVAILABLE"}
    context = {"agent": agent, "request": request, "request_path": claim.path, "request_id": request_id,
               "response_path": gateway.responses / claim.path.name, "response": response}
    monkeypatch.setattr(request_execution, "_provider_retry_budget", lambda _agent: 101.0)
    observed = {}

    def ask(_ask_context):
        scope = current_provider_retry_scope()
        previous = scope.begin_call()
        assert 0 < scope.remaining() <= 30
        assert provider_request_deadline() is None
        assert scope.slot_release is False

        # 模型层校验并记账后走相同生产确认回调。
        scope.note_success(*previous)
        fresh = read_json_file(claim.path)
        assert recovery.provider_retry_episode(fresh) is None
        assert recovery.provider_retry_recovery_times(fresh) == (0, None)
        assert recovery.provider_resume_count(fresh) == 0
        assert fresh["active_turn_recovery"]["provider_pin_execution"] == old["provider_pin_execution"]

        identity = scope.begin_call()
        assert identity != previous and scope.remaining() is None and scope.slot_release
        failed_at = time.time()
        scope.note_failure(failed_at)
        error = ProviderTransientError("后续调用的受控供应商错误")
        scope.annotate(error, wait=0.1)
        observed.update(identity=identity, failed_at=failed_at)
        raise error

    monkeypatch.setattr(request_execution, "_run_gateway_ask", ask)
    with pytest.raises(ProviderTransientError) as raised:
        request_execution._execute_gateway_request_body(context, None)
    identity, failed_at = observed["identity"], observed["failed_at"]
    marker = request_execution._provider_transient_turn_resume_marker(
        agent, context, response, None, failure=raised.value)

    assert marker["resume_count"] == 1
    assert (marker["logical_call_id"], marker["episode_generation"]) == identity
    assert marker["first_failed_at"] == failed_at
    assert marker["deadline_at"] == failed_at + 101


def test_gateway_history_exact_ready_revision_clears_legacy_anchor(gateway, tmp_path):
    request_id = "gwreq-history-episode"
    store = ConversationStore(tmp_path / "conversation")
    thread_id = store.threads.create().thread_id
    binding = {
        "schema_version": "gateway_conversation_claim.v1", "request_id": request_id,
        "task_id": f"gateway:{request_id}", "thread_id": thread_id,
    }
    claim = claim_request(gateway, _enqueue(
        gateway, request_id, conversation_claim=binding, history_preparation_retry_count=5,
        history_preparation_first_deferred_at=time.time() - 60,
    ))
    request = read_json_file(claim.path)
    agent = SimpleNamespace(conversation_store=store)
    context = GatewayAskRunContext(agent, request, claim.path, gateway.responses, request_id, None)
    conversation = SimpleNamespace(thread_id=thread_id, history_revision=store.messages.history_revision(thread_id))
    with request_binding.gateway_conversation_execution_lane(context, thread_id) as lane:
        assert lane is not None
        request_execution._acknowledge_gateway_history_preparation(context, conversation)
    fresh = read_json_file(claim.path)
    assert "history_preparation_retry_count" not in fresh
    assert "history_preparation_first_deferred_at" not in fresh
    assert fresh["conversation_claim"] == binding
    assert fresh["execution_attempt_id"] == claim.execution_attempt_id


@pytest.mark.parametrize("localized", [False, True])
def test_projection_deferral_requires_concrete_unstarted_read_proof(gateway, monkeypatch, localized):
    from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

    request_id = "gwreq-projection"
    claim = claim_request(gateway, _enqueue(gateway, request_id))
    request = read_json_file(claim.path)
    context = GatewayAskRunContext(None, request, claim.path, gateway.responses, request_id, None)
    scope = {"effect_scope": "projection_read", "effect_outcome": "not_started"} if localized else {}
    original = RuntimeDatabaseDeferred("generation_busy", **scope)

    def preflight(_load):
        raise original

    monkeypatch.setattr(request_execution.request_context, "preflight_gateway_conversation", preflight)
    expected = request_execution.GatewayProjectionReadDeferred if localized else RuntimeDatabaseDeferred
    with pytest.raises(expected) as raised:
        request_execution._run_gateway_ask(context)
    if localized:
        pending = raised.value
        assert pending.__cause__ is original
        assert pending.reason == "generation_busy"
        assert pending.effect_scope == "projection_read" and pending.effect_outcome == "not_started"
        assert (pending.request_id, pending.execution_attempt_id, pending.lease_epoch) == (
            request_id, claim.execution_attempt_id, claim.lease_epoch)
    else:
        assert raised.value is original
    assert read_json_file(claim.path) == request


def test_body_read_failure_does_not_replay_ask(gateway, monkeypatch):
    from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

    request_id = "gwreq-body-effects"
    claim = claim_request(gateway, _enqueue(gateway, request_id))
    request = read_json_file(claim.path)
    context = GatewayAskRunContext(None, request, claim.path, gateway.responses, request_id, None)
    original = RuntimeDatabaseDeferred("generation_busy", effect_scope="projection_read", effect_outcome="not_started")
    effects = []

    def execute(_context, *, captured):
        effects.append(claim.execution_attempt_id)
        raise original

    monkeypatch.setattr(request_execution.request_context, "preflight_gateway_conversation",
                        lambda _load: SimpleNamespace(thread_id=""))
    monkeypatch.setattr(request_execution, "_run_gateway_ask_with_model", execute)
    with pytest.raises(RuntimeDatabaseDeferred) as raised:
        request_execution._run_gateway_ask(context)
    assert raised.value is original
    assert effects == [claim.execution_attempt_id]
