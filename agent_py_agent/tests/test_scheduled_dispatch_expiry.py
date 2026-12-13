"""到期只回收领取；未启动取消、冻结交付和退出证据各走自己的原账。"""
from __future__ import annotations

import os

import pytest

from agent_py_agent.agent.conversation import task_resources
from agent_py_agent.agent.scheduler import repository as ledger
from agent_py_agent.agent.scheduler.monitor_attention import CANCEL_UNCONFIRMED_CODE
from agent_py_agent.tests.test_scheduled_claim_convergence import (
    _cancelled,
    _claim,
    _closed,
    _sweep,
)
from agent_py_agent.tests.test_scheduled_claim_convergence import case as case
from agent_py_agent.tests.test_scheduled_dispatch_evidence import _resume
from agent_py_agent.tests.test_scheduled_dispatch_evidence import (
    projection_clock as projection_clock,
)
from agent_py_agent.tests.test_scheduled_dispatch_recovery import _change
from agent_py_agent.tests.test_scheduled_dispatch_recovery import round_case as round_case


@pytest.fixture(autouse=True)
def _claim_birth(monkeypatch):
    # case 已模拟调度宿主存活；领取时也只用同一测试宿主的合成出生时间，不查机器进程。
    def birth(pid):
        assert pid == os.getpid()
        return "1.000000"

    monkeypatch.setattr(ledger, "process_start_time", birth)


def _retired_start(c, bound):
    if bound:
        token = _claim(c).claim_id
    else:
        token = c.repo.claim_run(c.key, now=1001, lease_seconds=10, wake_signal_id=c.signal.wake_signal_id)["claim_id"]
    c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1002)
    assert c.repo.release_run_claim(c.key, token, retired=True, now=1003)
    c.repo.cancel_job_runs(c.job, expected_version=c.repo.get_job(c.job)["version"])
    c.service.cancellation_handler = lambda row: None


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("confirmed", [False, True])
def test_retired_cancel_before_start_needs_exit_not_a_new_task(round_case, bound, confirmed):
    c = round_case
    _retired_start(c, bound)
    if confirmed:
        c.repo.record_cancel_cleanup(c.key, confirmed=True)
    c.agent.subagents.runtime_db = None
    _sweep(c, "page", 1004)
    assert c.repo.get_active_run(c.key)["status"] == "waiting" and not c.repo.history()[0]
    c.agent.subagents.runtime_db = c.db
    _sweep(c, "page", 1005)
    terminal = _closed(c, "cancelled" if confirmed else "unknown")
    assert not terminal["started_at"] and terminal["reexecutable"] is False
    assert (terminal.get("cancel_cleanup_confirmed") is True) == confirmed
    if not confirmed:
        assert terminal["error_code"] == CANCEL_UNCONFIRMED_CODE
    assert (c.key in c.repo.get_job(c.job).get("cancel_pending_run_ids", [])) != confirmed
    link = c.store.tasks.load(c.key)
    assert link.status == "cancelled" if bound else link is None
    assert c.repo.reserve_manual_run(c.job, now=1006)["run_id"] != c.key


@pytest.mark.parametrize("gap", ["detached", "foreground", "effect", "target", "running"])
def test_retired_start_cannot_close_across_a_gap(round_case, monkeypatch, gap):
    c = round_case
    _retired_start(c, False)
    if gap in {"detached", "foreground"}:
        def incomplete(thread, *, claim_scope_id):
            if bool(claim_scope_id) == (gap == "detached"):
                return {}, {"error_type": "unavailable"}
            return {}, None

        monkeypatch.setattr(c.store.claims, "load_report", incomplete)
    elif gap == "effect":
        _change(c, pending_effects={"operation": "pending"})
    elif gap == "target":
        _change(c, target_start={"phase": "started"})
    else:
        c.live = True
    _sweep(c, "page", 1010)
    assert c.repo.get_active_run(c.key)["status"] == "waiting" and c.repo.history() == ([], [])


def _delivery(c, kind):
    first = _claim(c)
    c.repo.mark_run_running(c.key, first.claim_id, now=1002)
    if kind == "saved":
        _change(c, execution_target={"kind": "script", "asset_id": "sample"}, use_llm=False)
        c.repo.record_rule_result(c.key, first.claim_id, {"value": 7}, target_outcome={
            "schema": "scheduler.target-outcome.v1", "run_id": c.key, "status": "succeeded",
            "response": "原结果", "error_code": "", "delivery_next_action": "retry_saved_result_delivery_without_execution",
        })
    elif kind == "notice":
        assert c.store.wakes.freeze_required_user_action(
            c.signal.wake_signal_id, thread_id=c.thread, task_id=c.key,
            actions=[{"schema": "required-user-action.v1", "kind": "credential_authentication_rejected",
                      "credential_ref": "cred_" + "0" * 32, "generation": 1}],
        )
    else:
        assert c.store.wakes.cache_delivery(c.signal.wake_signal_id, {
            "schema_version": "wake-owner-delivery.v2", "reason": c.signal.reason, "task_id": c.key,
            "content": "原结果", "external_sent": kind == "canonical", "canonical_pending": kind == "canonical",
        })
    if kind not in {"notice", "active"}:
        c.store.tasks.update_status({"task_id": c.key, "status": "completed", "expected_status": "active"})
    _change(c, reexecutable=False)
    assert c.service.release(first, now=1003)
    wake = c.store.wakes.pending_one(c.signal.wake_signal_id)
    claim = c.service.claim_wake(wake, now=1004, lease_seconds=10).claim
    assert claim and claim.run["started_at"] == 1002
    return claim, wake


@pytest.mark.parametrize("kind", ["saved", "frozen", "canonical", "active", "notice"])
def test_expired_delivery_claim_hands_back_only_the_original_result(round_case, kind):
    c = round_case
    claim, wake = _delivery(c, kind)
    _sweep(c, "page", 1015)
    row = c.repo.get_active_run(c.key)
    assert row and row["status"] == "queued" and not row["claim_id"]
    assert row["reexecutable"] is False and c.repo.history() == ([], [])
    assert c.store.wakes.pending_one(wake.wake_signal_id) == wake
    assert not c.service.release(claim, now=1016)
    successor = c.service.claim_wake(wake, now=1017).claim
    assert successor and successor.run["claim_epoch"] == claim.run["claim_epoch"] + 1
    assert successor.run["started_at"] == 1002
    if kind == "saved":
        assert successor.run["target_outcome"] == claim.run["target_outcome"]
        assert successor.run["structured_result"] == {"value": 7}


@pytest.mark.parametrize("gap", ["renewal", "wake", "process", "projection", "effect", "start"])
def test_frozen_result_never_authorizes_unproven_handoff(round_case, monkeypatch, gap):
    c = round_case
    claim, wake = _delivery(c, "frozen")
    if gap in {"renewal", "wake", "start"}:
        def intervene(*_args):
            if gap == "renewal":
                assert c.repo.heartbeat_run(c.key, claim.claim_id, lease_seconds=60, now=1015)
            elif gap == "start":
                c.repo.mark_run_running(c.key, claim.claim_id, now=1015)
            else:
                c.store.wakes.mark_handled(wake.wake_signal_id, now=1015)
            return False, False, []

        monkeypatch.setattr(task_resources, "round_process_facts", intervene)
    elif gap == "effect":
        _change(c, pending_effects={"delivery": "pending"})
    elif gap == "projection":
        c.agent.subagents.runtime_db = None
    else:
        c.live = True
    _sweep(c, "page", 1015)
    row = c.repo.get_active_run(c.key)
    assert row and row["claim_id"] == claim.claim_id and c.repo.history() == ([], [])
    if gap == "renewal":
        assert row["claim_expires_at"] == 1075
    elif gap == "start":
        assert row["status"] == "running"
    elif gap == "wake":
        assert c.store.wakes.pending_one(wake.wake_signal_id) is None


@pytest.mark.parametrize("field", ["receipts", "nonrepeatable", "tool"])
@pytest.mark.parametrize("pending", [False, True])
def test_expired_post_start_claim_moves_without_discarding_its_facts(round_case, field, pending):
    c = round_case
    claim = _resume(c)
    facts = {"receipts": {"effect_receipts": {"delivery:one": {"status": "sent"}}},
             "nonrepeatable": {"reexecutable": False}, "tool": {"use_llm": False}}[field]
    _change(c, **facts)
    if not pending:
        c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1005)
    _sweep(c, "page", 1015)
    row = c.repo.get_active_run(c.key)
    assert row and not row["claim_id"] and c.repo.history() == ([], [])
    assert all(row[key] == value for key, value in facts.items())
    if pending and field == "receipts":
        assert row["status"] == "queued"
    else:
        assert row["status"] == "waiting" and row["dispatch_retired"] is True
    assert not c.service.release(claim, now=1016)


def test_retired_saved_result_does_not_count_as_successful_delivery(round_case):
    c = round_case
    claim, wake = _delivery(c, "saved")
    c.store.wakes.mark_handled(wake.wake_signal_id, now=1005)
    _sweep(c, "page", 1015)
    _sweep(c, "page", 1016)
    row = _closed(c, "unknown")
    assert row["target_outcome"] == claim.run["target_outcome"]
    assert row["response"] == "原结果" and row["delivery_status"] == "unknown" and not row["reexecutable"]


def test_unmodified_live_delivery_does_not_poll_execution_on_each_tick(round_case):
    c = round_case
    claim, _ = _delivery(c, "canonical")
    calls = []
    c.agent.subagent_runs_for_request = lambda key, **kw: calls.append(key) or []
    c.live = True
    for instant in range(1015, 1020):
        _sweep(c, "page", instant)
    assert calls == [c.key] and c.repo.get_active_run(c.key) == claim.run
    c.live = False
    _sweep(c, "page", 1076)
    assert calls == [c.key, c.key] and c.repo.get_active_run(c.key)["status"] == "queued"


@pytest.mark.parametrize("live_again", [False, True])
def test_same_value_cleanup_reconfirmation_gets_a_fresh_probe(round_case, live_again):
    c = round_case
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    before = c.repo.get_active_run(c.key)
    c.live = True
    _sweep(c, "page", 1012)
    assert c.repo.get_active_run(c.key)["cancel_cleanup_confirmed"] is False
    c.live = live_again
    c.repo.record_cancel_cleanup(c.key, confirmed=True)
    assert c.repo.get_active_run(c.key) == before
    _sweep(c, "page", 1014)
    if live_again:
        assert c.repo.get_active_run(c.key)["cancel_cleanup_confirmed"] is False
    else:
        _closed(c, "cancelled")


def test_claim_clock_extension_at_equal_timestamp_invalidates_probe(round_case):
    c = round_case
    claim = _resume(c)
    c.live = True
    _sweep(c, "page", 1015)
    assert c.repo.get_active_run(c.key) == claim.run
    assert c.repo.heartbeat_run(c.key, claim.claim_id, lease_seconds=12, now=1004)
    updated = c.repo.get_active_run(c.key)
    assert updated["claim_expires_at"] == 1016 and updated["updated_at"] == claim.run["updated_at"]
    c.live = False
    _sweep(c, "page", 1017)
    assert c.repo.get_active_run(c.key)["status"] == "queued"
