"""定时派发：原发布收据、车道退出、末端唤醒与迟到绑定。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import runtime, store_wake_publication, task_resources
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.scheduler.service import SchedulerRunClaim
from agent_py_agent.tests.test_scheduled_claim_convergence import (
    _cancelled,
    _claim,
    _closed,
    _sweep,
)
from agent_py_agent.tests.test_scheduled_claim_convergence import case as case
from agent_py_agent.tests.test_scheduler_runtime import _scheduled_delivery_case


@pytest.fixture(autouse=True)
def projection_clock(monkeypatch):
    # 调度拍的 now 不控制 SQLite。只在本次退出取证内共用模拟时钟，保留真实开库、查询与读后核验。
    clock = SimpleNamespace(**vars(time))
    clock.now = 20.0
    clock.monotonic = lambda: clock.now
    read = task_resources._attempts_exited

    def read_snapshot(runtime, task_id):
        with monkeypatch.context() as scope:
            for module in (task_resources, readonly_sqlite, json_io, schema):
                scope.setattr(module, "time", clock)
            return read(runtime, task_id)

    monkeypatch.setattr(task_resources, "_attempts_exited", read_snapshot)
    return clock


def test_missing_committed_wake_settles_once_instead_of_stalling_the_dispatch_page(case, monkeypatch):
    c = case
    read = store_wake_publication._installed_signal

    def dropped(storage, frozen):
        if frozen.wake_signal_id == c.signal.wake_signal_id:
            return None
        return read(storage, frozen)

    monkeypatch.setattr(store_wake_publication, "_installed_signal", dropped)
    for now in (1012, 1013):
        c.service.enqueue_ready_runs(now=now)
    row = _closed(c, "failed")
    assert row["error_code"] == "SCHEDULER_WAKE_MISSING"
    assert not row["started_at"] and row["reexecutable"] is False
    notice, = c.repo.get_job(c.job)["attention"]["notices"]
    assert "唤醒" in notice["text"] and "/schedule" not in notice["text"]
    assert c.service.claim_wake(c.signal, now=1014).status == "stale"


def test_expires_before_first_bind_and_late_worker_cannot_resurrect_a_link(case):
    from agent_py_agent.agent.scheduler.repository import SchedulerNotFoundError

    c = case
    row = c.repo.claim_run(c.key, now=1001, lease_seconds=10, wake_signal_id=c.signal.wake_signal_id)
    _sweep(c, "page", 1012)
    assert _closed(c, "failed")["error_code"] == "SCHEDULER_START_TIMEOUT"
    with pytest.raises(SchedulerNotFoundError):
        c.service._prepare_task_link(SchedulerRunClaim(c.key, row["claim_id"], row), now=1013)
    assert c.store.tasks.load(c.key) is None


def test_expired_background_lane_needs_exit_evidence_before_cancel_converges(case, monkeypatch):
    from agent_py_agent.agent.concurrency import interrupt
    from agent_py_agent.agent.conversation import store_claims
    from agent_py_agent.agent.gateway_parts import daemon_metadata

    c = case
    _cancelled(c, confirmed=False)
    assert c.store.claims.acquire({"thread_id": c.thread, "task_id": c.key,
                                   "reason": c.signal.reason, "lease_seconds": 5, "now": 1002})
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _: True)
    monkeypatch.setattr(store_claims, "_safe_process_identity_is_live", lambda _: True)
    monkeypatch.setattr(store_claims, "_is_current_process_identity", lambda _: True)
    monkeypatch.setattr(interrupt, "is_interruptible_registered", lambda _: True)
    _sweep(c, "page", 1012)
    assert c.repo.get_active_run(c.key)["status"] == "running"
    monkeypatch.setattr(interrupt, "is_interruptible_registered", lambda _: False)
    _sweep(c, "page", 1013)
    assert not _closed(c, "unknown")["cancel_cleanup_confirmed"]
    following = c.repo.reserve_manual_run(c.job, now=1014)
    assert c.store.claims.acquire({"thread_id": c.thread, "task_id": following["run_id"],
                                   "reason": c.signal.reason, "lease_seconds": 10, "now": 1015})


def test_release_during_owner_stop_never_queues_the_cancelled_work(case):
    c = case
    claim = _cancelled(c, confirmed=True)
    assert c.service.release(claim, now=1005)
    parked = c.repo.get_active_run(c.key)
    assert parked["status"] == "waiting" and not parked["claim_id"]
    _sweep(c, "page", 1006)
    _closed(c, "cancelled")


def test_canonical_frozen_delivery_overrides_expired_claim(case):
    c = case
    claim = _claim(c)
    assert c.store.wakes.cache_delivery(c.signal.wake_signal_id, {
        "schema_version": "wake-owner-delivery.v2", "task_id": c.key, "reason": "scheduled_job_due",
        "content": "仅重投", "external_sent": False, "receipt_id": "", "ownership": "external",
    })
    _sweep(c, "page", 1012)
    assert c.repo.get_active_run(c.key)["claim_id"] == claim.claim_id
    assert c.repo.history() == ([], [])


def test_terminal_link_discovered_under_session_claim_does_not_strand_scheduler_claim(tmp_path, monkeypatch):
    c = _scheduled_delivery_case(tmp_path)
    key = c.signal.root_task_id
    service = c.agent.scheduler_service
    claim = service.claim_wake(c.signal, now=1001).claim
    c.scheduler._quota_fallback_wakes = set()

    def retire(_dependencies, request):
        assert request["task_id"] == key
        c.store.tasks.update_status({"task_id": key, "status": "cancelled", "expected_status": "active"})
        c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1002)
        return None

    monkeypatch.setattr(runtime.background_claim, "run_claimed", retire)
    outcome = runtime._execute_wake_signal(c.scheduler, c.signal, lifecycle_reason=c.signal.reason,
                                            reason=c.signal.reason, claim=claim, now=1002)
    assert outcome.terminal and not c.backend.prompts
    assert service.repository.get_active_run(key) is None
    row, = service.repository.history()[0]
    assert row["status"] == "cancelled" and not row["started_at"]
