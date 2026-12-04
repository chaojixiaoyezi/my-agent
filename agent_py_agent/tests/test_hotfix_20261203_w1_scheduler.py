"""调度续点、相位隔离、取消重试与配额拆批回归。"""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
from agent_py_agent.agent.scheduler.repository import (
    SchedulerCancelCleanupProof,
    SchedulerStateError,
    SchedulerStoreBusyError,
    scheduler_tick_deadline,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaAdmission, OwnerQuotaUnavailable
from agent_py_agent.tests.test_b3_closeout_scheduler_budget import _waiting_run
from agent_py_agent.tests.test_scheduler_service import _create, _setup


def _tick(service, clock, notify=lambda: None):
    service.prepare_tick_slice(now=1100, deadline=clock[0] + 0.075, limit=16, notify=notify)


def _waiting_cancel(repo, thread, name):
    run_id = _waiting_run(repo, thread, name=name)
    run = repo.get_active_run(run_id)
    job = repo.get_job(run["job_id"])
    repo.delete_job(job["job_id"], expected_version=job["version"], now=1000)
    return repo.get_active_run(run_id)


@pytest.mark.parametrize("remove_job", [False, True])
def test_active_cancel_receipt_requires_current_run_even_without_tombstone(tmp_path, remove_job):
    _store, thread, repo = _setup(tmp_path)
    run = _waiting_cancel(repo, thread, "old detached run")
    with repo._mutation_scope() as (state, admission):
        if remove_job:
            state["jobs"].pop(run["job_id"])
        else:
            state["jobs"][run["job_id"]]["cancel_pending_run_ids"] = []
        repo._write_store_unlocked(state, admission)

    proof = SchedulerCancelCleanupProof(run, active=True)
    stale = replace(proof, run={**run, "cancel_requested_at": 999})
    repo.record_cancel_cleanup(run["run_id"], confirmed=True, proof=stale)
    assert repo.get_active_run(run["run_id"]).get("cancel_cleanup_confirmed") is not True

    repo.record_cancel_cleanup(run["run_id"], confirmed=True, proof=proof)
    saved = repo.get_active_run(run["run_id"])
    assert saved["cancel_cleanup_confirmed"] is True
    assert saved["status"] == "waiting"


def test_cancel_budget_and_backoff_restart_or_changed_request(tmp_path, monkeypatch):
    store, thread, repo = _setup(tmp_path)
    run = _waiting_cancel(repo, thread, "unconfirmed")
    clock = [100.0]
    calls = []
    config = SimpleNamespace(orphan_supervision_interval_seconds=2, scheduler_cancel_retry_max_seconds=5)

    def service():
        return SchedulerService(
            repo, conversation_store=store,
            cancellation_handler=lambda row: calls.append((clock[0], row["cancel_requested_at"])),
            cancel_retry_config_provider=lambda: config,
        )

    current = service()
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: clock[0])
    load = repo.pending_cancellation_run_page

    def slow_load(page):
        for row in load(page):
            clock[0] += 1
            yield row

    with monkeypatch.context() as controlled:
        controlled.setattr(repo, "pending_cancellation_run_page", slow_load)
        _tick(current, clock)
    assert calls == []

    for timestamp in (101, 102, 103, 104, 106, 107, 111, 112):
        clock[0] = float(timestamp)
        _tick(current, clock)
    assert calls == [(101, 1000), (103, 1000), (107, 1000), (112, 1000)]

    with repo._mutation_scope() as (state, admission):
        state["runs"][run["run_id"]]["cancel_requested_at"] = 1001
        repo._write_store_unlocked(state, admission)
    clock[0] = 113
    _tick(current, clock)
    assert calls[-1] == (113, 1001)
    assert len(calls) == 5

    restarted = service()
    _tick(restarted, clock)
    assert calls[-2:] == [(113, 1001), (113, 1001)]


def test_dispatch_continues_prepare_and_attach_before_returning_to_first_phase(tmp_path, monkeypatch):
    store, thread, repo = _setup(tmp_path)
    job = _create(repo, thread.thread_id, name="dispatch resume")
    run_id = repo.reserve_manual_run(job["job_id"], now=900)["run_id"]
    service = SchedulerService(repo, conversation_store=store)
    clock = [100.0]
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: clock[0])
    phases = []
    original_admit = repo.admit_run_dispatch
    original_raise = store.wakes.raise_signal

    def slow_admit(*args, **kwargs):
        result = original_admit(*args, **kwargs)
        clock[0] += 0.1
        return result

    def slow_raise(*args, **kwargs):
        result = original_raise(*args, **kwargs)
        clock[0] += 0.1
        return result

    monkeypatch.setattr(repo, "recover_pending_asset_batch", lambda: phases.append("asset"))
    monkeypatch.setattr(repo, "reserve_due_runs", lambda **kwargs: None)
    monkeypatch.setattr(repo, "admit_run_dispatch", slow_admit)
    monkeypatch.setattr(store.wakes, "raise_signal", slow_raise)
    _tick(service, clock)
    assert repo.get_active_run(run_id)["dispatch_reserved"]
    assert not repo.get_active_run(run_id).get("dispatch_admitted")
    assert not store.wakes.pending()

    _tick(service, clock)
    signal, = store.wakes.pending()
    assert not repo.get_active_run(run_id)["wake_signal_id"]

    _tick(service, clock)
    assert repo.get_active_run(run_id)["wake_signal_id"] == signal.wake_signal_id
    assert phases == ["asset"]


def test_failed_due_phase_preserves_cursor_and_never_starves_dispatch_or_notify(tmp_path, monkeypatch, caplog):
    store, thread, repo = _setup(tmp_path)
    job = _create(repo, thread.thread_id, name="queued before due error")
    run_id = repo.reserve_manual_run(job["job_id"], now=900)["run_id"]
    service = SchedulerService(repo, conversation_store=store)
    clock = [100.0]
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: clock[0])
    marker = object()
    probes, notifications = [], []

    def failed_due(*, page, **_kwargs):
        probes.append((clock[0], page.after))
        page.after = marker
        raise RuntimeError("test due fault")

    monkeypatch.setattr(repo, "reserve_due_runs", failed_due)
    for timepoint in (100, 100.5, 101, 101.5, 103):
        clock[0] = timepoint
        _tick(service, clock, lambda: notifications.append(clock[0]))

    assert [(when, after is marker) for when, after in probes] == [(100, False), (101, True), (103, True)]
    assert notifications == [100, 100.5, 101, 101.5, 103]
    signal, = store.wakes.pending()
    assert repo.get_active_run(run_id)["wake_signal_id"] == signal.wake_signal_id
    assert sum("SCHEDULER_TICK_HELD phase=due" in row.message for row in caplog.records) == 1


def test_busy_logs_are_throttled_and_asset_recovery_restarts_from_phase_zero(tmp_path, monkeypatch, caplog):
    store, _thread, repo = _setup(tmp_path)
    service = SchedulerService(repo, conversation_store=store)
    clock = [100.0]
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: clock[0])
    effects = []

    busy_calls = []

    def busy(**_kwargs):
        busy_calls.append(clock[0])
        raise SchedulerStoreBusyError("busy", error_code="SCHEDULER_STORE_BUSY")

    monkeypatch.setattr(repo, "reserve_due_runs", busy)
    for _ in range(3):
        _tick(service, clock, lambda: effects.append("notify"))
    assert busy_calls == [100.0]
    assert effects == ["notify"] * 3
    assert sum("reason_code=SCHEDULER_STORE_BUSY" in row.message for row in caplog.records) == 1

    def require_asset_recovery(**_kwargs):
        raise SchedulerStateError("pending batch", error_code="SCHEDULER_ASSET_RECOVERY_REQUIRED")

    monkeypatch.setattr(repo, "reserve_due_runs", require_asset_recovery)
    clock[0] += 1.0
    _tick(service, clock, lambda: effects.append("notify"))
    assert effects == ["notify"] * 3
    monkeypatch.setattr(repo, "recover_pending_asset_batch", lambda: effects.append("asset"))
    _tick(service, clock, lambda: effects.append("notify"))
    assert effects[-2:] == ["asset", "notify"]


def test_misfire_batch_quota_refusal_retries_single_rows_without_duplicates(tmp_path, monkeypatch):
    _store, thread, repo = _setup(tmp_path)
    jobs = {_create(repo, thread.thread_id, name=f"long misfire {i}")["job_id"] for i in range(4)}
    with repo._mutation_scope() as (state, admission):
        for job_id in jobs:
            state["jobs"][job_id].update(prompt="用" * 12_000)
        repo._write_store_unlocked(state, admission)
    before = repo.store_path.read_bytes()
    size_attempts = []
    original_check = OwnerQuotaAdmission.check

    def check(admission, changes, *, bounded_control_growth_bytes=0, **kwargs):
        size = sum(change.final_size for change in changes if change.append and change.path == repo.history_path)
        if size:
            size_attempts.append(size)
        if size > bounded_control_growth_bytes:
            raise OwnerQuotaUnavailable("test dirty quota ledger", reason_code="reconciliation_pending")
        return original_check(admission, changes, bounded_control_growth_bytes=bounded_control_growth_bytes, **kwargs)

    monkeypatch.setattr(OwnerQuotaAdmission, "check", check)
    clock = [100.0]
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: clock[0])
    after = None

    def commit_page():
        nonlocal after
        page = SchedulerTickPage(clock[0] + 0.075, limit=16, after=after)
        with scheduler_tick_deadline(page.deadline):
            assert not repo.reserve_due_runs(now=1100, limit=16, page=page)
        after = page.after

    commit_page()
    assert repo.store_path.read_bytes() == before
    assert not repo.history_path.exists()
    for _ in jobs:
        commit_page()
    canonical = [json.loads(line) for line in repo.history_path.read_text().splitlines()]
    assert {row["job_id"] for row in canonical} == jobs
    assert len(canonical) == len(jobs)
    assert all(row["status"] == "skipped" for row in canonical)
    assert size_attempts[0] > 65_536
    assert len(size_attempts) == 5 and all(size < 65_536 for size in size_attempts[1:])
