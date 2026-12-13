"""退役、过期续跑与取消重核：同一 owner 的独立运行账、TaskLink 与模拟资源。"""
from __future__ import annotations

import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import task_resources as resources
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
from agent_py_agent.tests.test_scheduled_dispatch_recovery import _change
from agent_py_agent.tests.test_scheduled_dispatch_recovery import round_case as round_case


@pytest.fixture(autouse=True)
def projection_clock(round_case, monkeypatch):
    # 只给本用例的限时只读连接注入逻辑钟：截止点前/正好到期。目录、SQL 和代次守卫仍走原实现。
    state = SimpleNamespace(expired=False, reads=0)
    open_original = resources.RuntimeRepository._runtime_connection

    @contextmanager
    def controlled(repo, *, deadline=None):
        connection = open_original(repo, deadline=deadline)
        if not (repo.read_only and repo.existing_only and deadline is not None and repo.db_path == round_case.db.db_path):
            with connection as db:
                yield db
            return
        state.reads += 1
        snapshot = deadline if state.expired else deadline - resources.EVIDENCE_DB_WAIT_SECONDS
        clock = SimpleNamespace(**vars(time))
        clock.monotonic = lambda: snapshot
        with monkeypatch.context() as patch:
            for module in (json_io, readonly_sqlite, schema):
                patch.setattr(module, "time", clock)
            with connection as db:
                yield db

    monkeypatch.setattr(resources.RuntimeRepository, "_runtime_connection", controlled)
    return state


def test_incomplete_projection_preserves_confirmation_until_next_complete_sweep(round_case, projection_clock):
    c = round_case
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    before = c.repo.get_active_run(c.key)
    generation = c.repo._claim_store_generation()
    projection_clock.expired = True
    _sweep(c, "page", 1012)
    assert projection_clock.reads > 0 and c.repo._claim_store_generation() == generation
    assert c.repo.get_active_run(c.key) == before and before["cancel_cleanup_confirmed"] is True
    assert c.repo.history() == ([], [])
    projection_clock.expired = False
    _sweep(c, "page", 1013)
    assert _closed(c, "cancelled")["cancel_cleanup_confirmed"] is True


def _node(c, task, key):
    return c.db.create_agent_run(task_run_id=task, run_id=key, role="main")["agent_run_id"]


@pytest.mark.parametrize("gap", ["unstarted", "terminal_without_attempt", "agent_still_open"])
def test_incomplete_agent_is_neither_exit_nor_positive_live_evidence(round_case, gap):
    c = round_case
    node = _node(c, c.db.create_task_run(task_id=c.key)["task_run_id"], c.key)
    if gap == "terminal_without_attempt":
        with c.db.transaction() as db:
            db.execute("UPDATE agent_runs SET status='cancelled' WHERE agent_run_id=?", (node,))
    elif gap == "agent_still_open":
        attempt = c.db.create_attempt(node)
        with c.db.transaction() as db:
            db.execute("UPDATE agent_attempts SET status='done' WHERE attempt_id=?", (attempt["attempt_id"],))
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    before = c.repo.get_active_run(c.key)
    assert c.service.reconcile_waiting_run(c.key, now=1012) is None
    assert c.repo.get_active_run(c.key) == before and c.repo.history() == ([], [])
    assert not c.repo.reserve_due_runs(now=1600)


def _live_child(c):
    c.agent.subagent_runs_for_request = lambda *_a, **_kw: [SimpleNamespace(id="sample-child", status="RUNNING")]


@pytest.mark.parametrize("source", ["child", "pending", "unknown"])
def test_live_evidence_reopens_confirmed_stop_despite_incomplete_sibling(round_case, source):
    c = round_case
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    if source == "child":
        _live_child(c)
    else:
        task = c.db.create_task_run(task_id=c.key)["task_run_id"]
        pair = [c.db.create_attempt(_node(c, task, key))["attempt_id"] for key in (c.key, "peer")]
    # SQL 不保证行序；交换两个节点的状态，两种次序都必须看见运行中的节点。
    for index in range(1 if source == "child" else 2):
        if source != "child":
            with c.db.transaction() as db:
                db.execute("UPDATE agent_attempts SET status=CASE WHEN attempt_id=? THEN ? ELSE 'running' END",
                           (pair[index], source))
        assert c.service.reconcile_waiting_run(c.key, now=1012 + index) is None
        assert c.repo.get_active_run(c.key)["cancel_cleanup_confirmed"] is False
        assert [row["run_id"] for row in c.repo.pending_cancellation_runs(include_review=False)] == [c.key]
        c.repo.record_cancel_cleanup(c.key, confirmed=True)


def test_live_child_observation_cannot_reset_a_new_confirmation(round_case, monkeypatch):
    c = round_case
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    _live_child(c)
    attempts = []
    original = c.repo.record_cancel_cleanup

    def confirm_again(key, **kwargs):
        attempts.append(kwargs["confirmed"])
        original(key, confirmed=True)
        return original(key, **kwargs)

    monkeypatch.setattr(c.repo, "record_cancel_cleanup", confirm_again)
    assert c.service.reconcile_waiting_run(c.key, now=1012) is None
    assert attempts == [False] and c.repo.get_active_run(c.key)["cancel_cleanup_confirmed"] is True


@pytest.mark.parametrize("bound", [False, True])
def test_retired_first_dispatch_can_settle_after_a_temporary_lane_gap(round_case, monkeypatch, bound):
    c = round_case
    if bound:
        claim = _claim(c)
    else:
        row = c.repo.claim_run(c.key, now=1001, lease_seconds=10, wake_signal_id=c.signal.wake_signal_id)
        claim = SchedulerRunClaim(c.key, row["claim_id"], row)
    c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1002)
    with monkeypatch.context() as patch:
        patch.setattr(c.store.claims, "load_report", lambda *_a, **_kw: ({}, {"error_type": "unavailable"}))
        assert not resources.retire_dispatch(c.service, claim, now=1003)
        assert c.repo.get_active_run(c.key)["dispatch_retired"] is True
        assert not c.service.reconcile_waiting_run(c.key, now=1004)
    _sweep(c, "page", 1005)
    final = _closed(c, "failed")
    assert final["error_code"] == "SCHEDULER_WAKE_RETIRED" and not final["reexecutable"]
    link = c.store.tasks.load(c.key)
    assert link.status == "cancelled" if bound else link is None
    assert not c.service.release(claim, now=1006)


@pytest.mark.parametrize(("task_status", "expected"), [("completed", "done"), ("blocked", "failed")])
def test_expired_stop_accepts_a_different_terminal_link(round_case, task_status, expected):
    c = round_case
    claim = _claim(c)
    c.repo.mark_run_running(c.key, claim.claim_id, now=1002)
    c.repo.cancel_job_runs(c.job, expected_version=c.repo.get_job(c.job)["version"])
    c.store.tasks.update_status({"task_id": c.key, "status": task_status, "expected_status": "active"})
    c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1003)
    c.repo.record_cancel_cleanup(c.key, confirmed=True)
    _sweep(c, "page", 1012)
    assert _closed(c, expected)["cancel_cleanup_confirmed"] is True
    assert c.store.tasks.load(c.key).status == task_status


def _resume(c):
    first = _claim(c)
    c.repo.mark_run_running(c.key, first.claim_id, now=1002)
    assert c.service.release(first, now=1003)
    return c.service.claim_wake(c.signal, now=1004, lease_seconds=10).claim


@pytest.mark.parametrize("wake", ["pending", "gone", "live", "unknown", "renewed", "changed", "effect"])
def test_expired_resumed_claim_checks_lane_execution_and_original_wake(round_case, monkeypatch, wake):
    c = round_case
    claim = _resume(c)
    if wake == "gone":
        c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1005)
    elif wake == "live":
        c.live = True
    elif wake == "unknown":
        c.agent.subagents.runtime_db = None
    elif wake == "effect":
        _change(c, pending_effects={"turn": "pending"})
    elif wake in {"renewed", "changed"}:
        def intervene(*_args):
            if wake == "renewed":
                assert c.repo.heartbeat_run(c.key, claim.claim_id, lease_seconds=60, now=1015)
            else:
                c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1015)
            return False, False, []

        monkeypatch.setattr(resources, "round_process_facts", intervene)
    _sweep(c, "page", 1015)
    row = c.repo.get_active_run(c.key)
    assert row["started_at"] == 1002 and c.repo.history() == ([], [])
    if wake == "pending":
        assert row["status"] == "queued" and not row["claim_id"]
        assert not c.service.release(claim, now=1016)
        successor = c.service.claim_wake(c.signal, now=1017).claim
        assert successor.run["claim_epoch"] == claim.run["claim_epoch"] + 1
    elif wake == "gone":
        assert row["status"] == "waiting" and row["dispatch_retired"] and not row["claim_id"]
        c.store.tasks.update_status({"task_id": c.key, "status": "blocked", "expected_status": "active"})
        _sweep(c, "page", 1016)
        _closed(c, "failed")
    else:
        assert row["status"] == "claimed" and row["claim_id"] == claim.claim_id
        if wake == "renewed":
            assert row["claim_expires_at"] > 1015


@pytest.mark.parametrize("terminal", [False, True])
def test_periodic_retired_checks_skip_active_and_pace_held_terminal(round_case, terminal):
    c = round_case
    claim = _resume(c)
    c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1005)
    assert c.repo.release_run_claim(c.key, claim.claim_id, now=1006, retired=True)
    if terminal:
        c.store.tasks.update_status({"task_id": c.key, "status": "blocked", "expected_status": "active"})
    checks = []
    c.live = True

    def children(key, *, limit):
        checks.append(key)
        return []

    c.agent.subagent_runs_for_request = children
    for now in (1012, 1013, 1014):
        _sweep(c, "page", now)
    assert checks == ([c.key] if terminal else [])
    assert c.repo.get_active_run(c.key)["status"] == "waiting"
    if terminal:
        c.live = False
        _sweep(c, "page", 1075)
        _closed(c, "failed")


def test_only_one_immediate_retry_on_incomplete_evidence_then_recheck_a_changed_row(round_case):
    c = round_case
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    c.agent.subagents.runtime_db = None
    reads = []
    c.agent.subagent_runs_for_request = lambda key, **kw: reads.append(key) or []
    for now in range(1012, 1018):
        _sweep(c, "page", now)
    assert reads == [c.key, c.key]
    assert c.repo.get_active_run(c.key)["cancel_cleanup_confirmed"] is True
    _change(c, waiting_since=1018)
    c.agent.subagents.runtime_db = c.db
    _sweep(c, "page", 1019)
    assert reads == [c.key] * 3
    _closed(c, "cancelled")


def test_retired_start_requires_positive_exit_even_before_first_handoff(round_case):
    c = round_case
    claim = _claim(c)
    c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1002)
    c.live = True
    assert not resources.retire_dispatch(c.service, claim, now=1003)
    assert c.repo.get_active_run(c.key)["status"] == "waiting"
    c.live = False
    assert c.service.reconcile_waiting_run(c.key, now=1004)
    assert _closed(c, "failed")["error_code"] == "SCHEDULER_WAKE_RETIRED"


@pytest.mark.parametrize("source", ["child", "process"])
def test_positive_liveness_skips_remaining_execution_queries(round_case, monkeypatch, source):
    c = round_case
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    if source == "child":
        _live_child(c)
        monkeypatch.setattr(resources, "round_process_facts", lambda *_a: pytest.fail("process after live child"))
    else:
        c.live = True
    monkeypatch.setattr(resources, "RuntimeRepository", lambda *_a, **_kw: pytest.fail("SQL after live resource"))
    assert not c.service.reconcile_waiting_run(c.key, now=1012)
    assert c.repo.get_active_run(c.key)["cancel_cleanup_confirmed"] is False
