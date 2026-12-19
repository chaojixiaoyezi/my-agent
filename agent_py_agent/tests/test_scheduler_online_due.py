"""同一网关代次下的排队耗时不算停机，真实重启仍按原策略认定过期。"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import SchedulerRepository, SchedulerRunFinish
from agent_py_agent.agent.scheduler.schedule import default_misfire_grace_seconds
from agent_py_agent.tests.test_scheduler_prepare_progress import due_job as due_job


@pytest.fixture
def interval(due_job, tmp_path):
    service, target = due_job
    repo = service.repository
    repo.due_index = SchedulerDueIndex(tmp_path / "global_index" / "scheduler_due.sqlite3")
    target = repo.get_job(target["job_id"])
    schedule = {"kind": "every", "every_seconds": 120, "anchor_at": 1000, "timezone": "UTC"}
    job = repo.update_job(target["job_id"], expected_version=target["version"], now=950, patch={
        "schedule": schedule, "misfire_grace_seconds": default_misfire_grace_seconds(schedule),
    })
    assert job["next_run_at"] == 1000 and job["misfire_grace_seconds"] == 60
    assert job["policy"]["misfire"] == "skip"
    return service, job


def _register(repo, started, monkeypatch):
    # 注册用另一实例，与 Gateway 的全局调度入口和各 owner 仓库共享同一个物理索引。
    index = SchedulerDueIndex(repo.due_index.path)
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: started)
        return index.add_gateway_due_consumer(lambda *args: None, lambda *args: None)


def _finish(repo, run, now):
    rid = run["run_id"]
    claim = repo.claim_run(rid, lease_seconds=60, now=now)
    assert claim["claim_epoch"] == 1
    repo.mark_run_running(rid, claim["claim_id"], now=now)
    repo.finish_run(rid, claim["claim_id"], SchedulerRunFinish(status="done", now=now + 1))


def test_live_gateway_lease_churn_cannot_skip_delayed_reservation(interval, monkeypatch):
    service, job = interval
    repo = service.repository
    remove = _register(repo, 990, monkeypatch)
    try:
        for now in (1000, 1030, 1061):
            assert len(repo.due_index.claim_due_owners(now=now)) == 1
        clock = time.monotonic()
        monkeypatch.setattr(time, "monotonic", lambda: clock)
        for _ in range(12):
            ids = service.prepare_tick_slice(now=1061, deadline=clock + 1, limit=16, direct_history=True)
            if ids:
                break
        assert ids
        wake, = service.conversation_store.wakes.pending()
        run = repo.get_active_run(wake.root_task_id)
        assert run["scheduled_for"] == 1000 and run["wake_signal_id"] == ids[0]
        assert repo.get_job(job["job_id"])["next_run_at"] == 1120
        assert not repo.history(job_id=job["job_id"])[0]
    finally:
        remove()


@pytest.mark.parametrize("reserve_at", [1000, 1241])
def test_online_backlog_keeps_each_due_slot_once_across_start_and_finish(interval, monkeypatch, reserve_at):
    service, job = interval
    repo = service.repository
    remove = _register(repo, 990, monkeypatch)
    try:
        for index, slot in enumerate((1000, 1120, 1240)):
            now = reserve_at if index == 0 else 1241 + index * 2
            run, = repo.reserve_due_runs(now=now)
            assert run["scheduled_for"] == slot
            assert not repo.reserve_due_runs(now=now)
            _finish(repo, run, 1241 + index * 2)
            assert repo.get_job(job["job_id"])["next_run_at"] == slot + 120
        rows, errors = repo.history(job_id=job["job_id"])
        assert not errors
        assert sorted((r["scheduled_for"], r["status"]) for r in rows) == [
            (1000, "done"), (1120, "done"), (1240, "done"),
        ]
        assert not repo.reserve_due_runs(now=1300)
    finally:
        remove()


@pytest.mark.parametrize("policy", ["skip", "coalesce"])
def test_restart_keeps_downtime_policy(interval, monkeypatch, policy):
    service, job = interval
    repo = service.repository
    if policy == "coalesce":
        job = repo.update_job(job["job_id"], expected_version=job["version"], now=960,
                              patch={"policy": {"misfire": policy}})
    stop = _register(repo, 970, monkeypatch)
    stop()
    reopened = SchedulerRepository(repo.root, owner_provider=repo.owner["provider"], owner_kind=repo.owner["kind"],
                                   owner_id=repo.owner["id"], due_index=SchedulerDueIndex(repo.due_index.path))
    remove = _register(reopened, 1061, monkeypatch)
    try:
        runs = reopened.reserve_due_runs(now=1061)
        rows, errors = reopened.history(job_id=job["job_id"])
        assert not errors
        if policy == "skip":
            assert not runs
            assert [(row["scheduled_for"], row["error_code"]) for row in rows] == [
                (1000, "SCHEDULER_MISFIRE_GRACE_EXPIRED"),
            ]
        else:
            assert [row["scheduled_for"] for row in runs] == [1000]
            assert not rows
        assert reopened.get_job(job["job_id"])["next_run_at"] == 1120
    finally:
        remove()


def test_first_page_observation_survives_due_scan_overrun(interval, monkeypatch):
    service, job = interval
    repo = service.repository
    clock = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: clock)
    assert service.prepare_tick_slice(now=1000, deadline=clock + 1, limit=16) == []
    assert service._tick_progress.after["due"] is not None
    for _ in range(11):
        if service.prepare_tick_slice(now=1061, deadline=clock + 1, limit=16):
            break
    signal, = service.conversation_store.wakes.pending()
    run = repo.get_active_run(signal.root_task_id)
    assert run["job_id"] == job["job_id"] and run["scheduled_for"] == 1000
    assert not repo.history(job_id=job["job_id"])[0]
