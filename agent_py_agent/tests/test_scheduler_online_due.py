"""同一网关代次下的排队耗时不算停机，真实重启仍按原策略认定过期。"""
from __future__ import annotations

import math
import time

import pytest

from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import (
    SchedulerRepository,
    SchedulerRunFinish,
    _regular_plan,
)
from agent_py_agent.agent.scheduler.schedule import compute_next_run, default_misfire_grace_seconds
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
    # 各步时间由 now 传入。墙钟从注册时刻起随单调钟整秒地走：注册时刻正好是 started，机器再慢也不会被看成一次拨动。
    index = SchedulerDueIndex(repo.due_index.path)
    offset = started - time.monotonic()
    monkeypatch.setattr(time, "time", lambda: float(math.floor(offset + time.monotonic())))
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


# 01-01 起：网关没开而错过的，默认开起来后补跑一次；自己定了更短宽限的照旧跳过。
@pytest.mark.parametrize("policy", ["skip", "coalesce", "strict"])
def test_restart_keeps_downtime_policy(interval, monkeypatch, policy):
    service, job = interval
    repo = service.repository
    patch = {"misfire_grace_seconds": 30} if policy == "strict" else {"policy": {"misfire": policy}}
    job = repo.update_job(job["job_id"], expected_version=job["version"], now=960, patch=patch)
    stop = _register(repo, 970, monkeypatch)
    stop()
    reopened = SchedulerRepository(repo.root, owner_provider=repo.owner["provider"], owner_kind=repo.owner["kind"],
                                   owner_id=repo.owner["id"], due_index=SchedulerDueIndex(repo.due_index.path))
    remove = _register(reopened, 1061, monkeypatch)
    try:
        runs = reopened.reserve_due_runs(now=1061)
        rows, errors = reopened.history(job_id=job["job_id"])
        assert not errors
        if policy == "strict":
            assert not runs
            assert [(row["scheduled_for"], row["error_code"]) for row in rows] == [
                (1000, "SCHEDULER_MISFIRE_GRACE_EXPIRED"),
            ]
        else:
            assert [(row["scheduled_for"], row["missed_until"]) for row in runs] == [(1000, 1061)]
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


def test_slots_skipped_by_a_forward_clock_jump_become_one_round(interval, monkeypatch):
    service, job = interval
    repo = service.repository
    clock = [990.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    remove = SchedulerDueIndex(repo.due_index.path).add_gateway_due_consumer(lambda *args: None, lambda *args: None)
    try:
        clock[0] = 990.0 + 7200
        run, = repo.reserve_due_runs(now=clock[0])
        assert run["scheduled_for"] == 1000
        _finish(repo, run, clock[0])
        assert repo.get_job(job["job_id"])["next_run_at"] == 8200
        assert not repo.reserve_due_runs(now=clock[0] + 5)
        run, = repo.reserve_due_runs(now=8200)
        assert run["scheduled_for"] == 8200
    finally:
        remove()


@pytest.mark.parametrize("expression,moved_back,expected", [
    ("0 * * * *", 86400, 3600),  # 每小时一轮：按新时间继续，不空等一天
    ("0 9 * * *", 3600, None),  # 每天一轮：今天的已经跑过，不在一小时后再跑一遍
    ("0 * * * *", 2, None),
])
def test_calendar_plan_after_the_clock_moved_back(expression, moved_back, expected):
    schedule = {"kind": "cron", "expression": expression, "timezone": "UTC"}
    ran_at = 9 * 3600.0 + 86400
    plan = {"schedule": schedule, "next_run_at": compute_next_run(schedule, after=ran_at)}
    now = ran_at + 1 - moved_back
    replanned = _regular_plan(plan, now)
    assert replanned["next_run_at"] == (plan["next_run_at"] if expected is None else ran_at - moved_back + expected)
    assert _regular_plan(replanned, now) is replanned
