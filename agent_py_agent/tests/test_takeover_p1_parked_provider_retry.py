"""真实 HTTP 模型等待停泊后，仍按原领取代次和首次故障预算回队。"""
from threading import Event

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry
from agent_py_agent.agent.gateway_parts import request_worker as rw
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.request_continuation import read_model_wait_closeout
from agent_py_agent.tests.test_takeover_26_release_integration import _ModelEndpoint
from agent_py_agent.tests.test_takeover_26_release_integration import wire as wire


def test_parked_http_503_requeues_with_exact_generation_and_deadline(wire, monkeypatch):
    entered, release = Event(), Event()
    post = _ModelEndpoint.do_POST

    def hold_first_post(endpoint):
        if not entered.is_set():
            entered.set()
            assert release.wait(15)
        post(endpoint)

    monkeypatch.setattr(_ModelEndpoint, "do_POST", hold_first_post)
    request_id = wire.ask("alpha-wire")
    try:
        assert wire.dispatcher._continuations is not None
        assert wire.submit() == 1
        assert entered.wait(10)
        with wire.dispatcher._future_gate:
            [(future, (claim, *_))] = wire.dispatcher._request_futures.items()
        # 唯一物理 dispatch 工位应可执行后续片，即使 HTTP 仍停在供应商。
        wire.dispatcher._executor.submit(lambda: None).result(timeout=3)
        assert not future.done()
        assert rw.admission.snapshot()["total"] == 1
        prepared = read_model_wait_closeout(read_json_file(claim.path))
        assert prepared is not None and prepared["phase"] == "prepared"
        assert (prepared["request_id"], prepared["execution_attempt_id"], prepared["lease_epoch"]) == (
            request_id, claim.execution_attempt_id, claim.lease_epoch,
        )
        assert not wire.terminal(request_id)
        wire.clock.advance_to(wire.clock.now + 3)
        failed_at = wire.clock.now
    finally:
        release.set()
    wire.collect()
    requeued = wire.pending(request_id)
    recovery = requeued["active_turn_recovery"]
    deadline = failed_at + retry.provider_transient_total_budget_seconds(wire.agent.runtime_guard_policy)
    assert recovery["request_id"] == request_id
    assert recovery["dead_execution_attempt_id"] == claim.execution_attempt_id
    assert recovery["provider_first_failed_at"] == pytest.approx(failed_at)
    assert recovery["provider_retry_deadline_at"] == pytest.approx(deadline)
    assert recovery["provider_resume_count"] == 1
    assert failed_at < float(requeued["not_before_at"]) < deadline
    assert [event["status"] for event in wire.endpoint.response_events] == [503]
    assert not wire.terminal(request_id)

    # 同一供应商窗口阻挡另一个回合的首发，不能把已知未发送记为实际失败。
    peer_id = wire.ask("peer-wire", conversation="peer-chat")
    assert wire.dispatch() == 1
    peer = wire.pending(peer_id)
    peer_recovery = peer["active_turn_recovery"]
    assert peer_recovery["provider_first_failed_at"] == 0
    assert peer_recovery["provider_retry_deadline_at"] == 0
    assert wire.endpoint.attempts == ["alpha-wire"]
    wire.stop(peer_id, peer, conversation="peer-chat")

    wire.restart(monkeypatch)
    wire.clock.advance_to(deadline + 0.01)
    assert wire.dispatch() == 1
    terminal = wire.terminal(request_id)
    assert terminal["lease_epoch"] > claim.lease_epoch
    assert terminal["terminal_response"]["error_code"] == "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"
    assert wire.endpoint.attempts == ["alpha-wire"]
    assert not wire.pending(request_id)
    assert not rw.admission.conversation_pins()
