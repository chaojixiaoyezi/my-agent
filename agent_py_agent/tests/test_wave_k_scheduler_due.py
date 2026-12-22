"""调度预约、错峰派发和事件依赖的双渠道回归。"""

import sqlite3
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.scheduler import schedule
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_scheduler_event_sources import event
from agent_py_agent.tests.test_scheduler_event_sources import schedule as event_schedule


@pytest.fixture(params=[("local", "main", "main"), ("feishu", "group", "group-1")], ids=["tui", "feishu"])
def scheduler_case(tmp_path, monkeypatch, request):
    provider, kind, identity = request.param
    owner = resolve_owner_home(tmp_path, OwnerIdentity(provider, kind, identity))
    clock = [900.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    index = SchedulerDueIndex(tmp_path / "scheduler_due.sqlite3")

    def restart():
        return SchedulerRepository(
            owner.scheduler_dir, owner_provider=provider, owner_kind=kind, owner_id=owner.owner_id,
            due_owner_id=identity, due_index=index,
        )

    return restart, index, clock, tmp_path


@pytest.mark.parametrize("rollout", ["current", "repaired", "repair-still-pending"])
def test_cold_owner_reserves_at_slot_and_staggers_only_dispatch(scheduler_case, monkeypatch, rollout):
    restart, index, clock, home = scheduler_case
    repo = restart()
    monkeypatch.setattr(schedule, "monitor_jitter_seconds", lambda *args, **kwargs: 20)
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="一次性监控", prompt="运行固定资产", thread_id="thread-1",
        schedule={"kind": "at", "at": 1000, "timezone": "UTC"}, policy={"misfire": "skip"},
        misfire_grace_seconds=5, execution_target={"kind": "script", "asset_id": "monitor", "pinned_version": 1},
        now=clock[0],
    ))
    if rollout != "current":
        with closing(sqlite3.connect(index.path, isolation_level=None)) as conn:
            conn.execute("UPDATE scheduler_due_owners SET next_due_at=1020, updated_at=901")
        assert index.next_due_at(repo.due_owner) == 1020
        assert index.next_due_at(conservative_legacy=True) == 990
        assert index.claim_due_owners(now=989, conservative_legacy=True) == []
        assert [row.next_due_at for row in index.claim_due_owners(now=990, conservative_legacy=True)] == [1020]
        assert index.next_due_at(conservative_legacy=True) == 991
        if rollout == "repaired":
            clock[0] = 992
            assert index.repair_due_projection_page(home, now=clock[0], limit=1, retry_delay=30, slice_seconds=1) is None
    expected_projection = 1020 if rollout == "repair-still-pending" else 1000
    assert index.next_due_at(repo.due_owner) == expected_projection
    assert index.claim_due_owners(now=999) == []

    clock[0] = 1000
    assert [row.next_due_at for row in index.claim_due_owners(
        now=clock[0], conservative_legacy=True,
    )] == [expected_projection]
    repo = restart()
    run, = repo.reserve_due_runs(now=clock[0])
    assert run["job_id"] == job["job_id"] and run["scheduled_for"] == 1000
    assert [row.next_due_at for row in index.snapshot()] == [1020]
    assert schedule.monitor_dispatch_after(run, owner_id=repo.owner["id"]) == 1020
    assert repo.history() == ([], [])


def _complete_upstream(repo, job_id, clock, *, result):
    run = repo.reserve_manual_run(job_id, rule_id="upstream", now=clock[0])
    clock[0] += 2
    claim = repo.claim_run(run["run_id"], lease_seconds=120, now=clock[0])
    repo.mark_run_running(run["run_id"], claim["claim_id"], now=clock[0])
    repo.record_rule_result(run["run_id"], claim["claim_id"], {"ready": result})
    repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=clock[0]))


def _event_monitor(repo, now, *, max_age_seconds=0):
    source = event_schedule()
    if repo.owner["provider"] == "local":
        source["source"].update(subscriber_actor_id="ou_monitor", authorization_source="personal_rule_oauth")
    rules = [
        {"id": "upstream", "name": "上游", "use_llm": True, "prompt": "确认状态",
         "schedule": {"kind": "at", "at": 1500, "timezone": "UTC"}},
        {"id": "event", "name": "事件", "use_llm": True, "prompt": "研判消息",
         "schedule": source, "depends_on": ["upstream"],
         "condition": {"rule_id": "upstream", "pointer": "/ready", "op": "truthy", "max_age_seconds": max_age_seconds}},
    ]
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="依赖监控", prompt="", thread_id="thread-1", schedule={}, rules=rules,
        creator={"channel": "feishu", "actor_id": "ou_monitor"}, now=now,
    ))
    return job, rules


def test_unmet_event_dependency_keeps_batch_without_spinning_and_rechecks_on_write(scheduler_case):
    restart, index, clock, _home = scheduler_case
    repo = restart()
    job, rules = _event_monitor(repo, clock[0])
    job_id = job["job_id"]
    clock[0] = 1000
    incoming = event()
    assert repo.accept_source_event(incoming, now=clock[0])["status"] == "accepted"
    repo = restart()
    store_before = repo.store_path.read_bytes()
    for current in (1000, 1031, 1062):
        clock[0] = current
        assert index.next_due_at(repo.due_owner) == 1500
        assert index.claim_due_owners(now=current) == []
        assert repo.reserve_event_runs(now=current) == []
    assert repo.store_path.read_bytes() == store_before

    _complete_upstream(repo, job_id, clock, result=False)
    assert index.next_due_at(repo.due_owner) == 1500
    assert repo.reserve_event_runs(now=clock[0]) == []
    _complete_upstream(repo, job_id, clock, result=True)
    assert index.next_due_at(repo.due_owner) == clock[0]

    clock[0] += 1
    rules[0]["prompt"] = "重新核对上游状态"
    current_job = repo.get_job(job_id)
    updated = repo.update_job(job_id, patch={"rules": rules}, expected_version=current_job["version"], now=clock[0])
    assert updated["rules"][0]["definition_generation"] > current_job["rules"][0]["definition_generation"]
    assert index.next_due_at(repo.due_owner) == 1500
    assert repo.reserve_event_runs(now=clock[0]) == []
    assert repo.get_job(job_id)["event_source_state"]["event"]["pending"] == [incoming]

    _complete_upstream(repo, job_id, clock, result=True)
    clock[0] += 1
    upstream = repo.reserve_manual_run(job_id, rule_id="upstream", now=clock[0])
    clock[0] += 2
    assert repo.claim_run(upstream["run_id"], lease_seconds=120, now=clock[0])
    # 在途规则仅占本车道，先前已确认的同代上游结果仍可供下游读取。
    assert index.next_due_at(repo.due_owner) == clock[0]
    run, = repo.reserve_event_runs(now=clock[0])
    assert run["rule_id"] == "event" and run["event_batch"] == [incoming]
    assert repo.get_job(job_id)["event_source_state"]["event"]["pending"] == []


@pytest.mark.parametrize("paged", [False, True], ids=["direct", "gateway-page"])
def test_event_condition_aging_withdraws_claimed_projection_and_keeps_batch(scheduler_case, paged):
    restart, index, clock, _home = scheduler_case
    repo = restart()
    job, _ = _event_monitor(repo, clock[0], max_age_seconds=5)
    clock[0] = 1000
    _complete_upstream(repo, job["job_id"], clock, result=True)
    next_upstream = repo.reserve_manual_run(job["job_id"], rule_id="upstream", now=clock[0])
    clock[0] += 2
    claim = repo.claim_run(next_upstream["run_id"], lease_seconds=120, now=clock[0])
    clock[0] += 3
    incoming = event()
    assert repo.accept_source_event(incoming, now=clock[0])["status"] == "accepted"
    assert index.next_due_at(repo.due_owner) == clock[0]

    clock[0] += 1
    assert len(index.claim_due_owners(now=clock[0])) == 1
    repo = restart()
    page = SchedulerTickPage(time.monotonic() + 2, 16) if paged else None
    assert repo.reserve_event_runs(now=clock[0], page=page) == []
    assert index.next_due_at(repo.due_owner) == claim["claim_expires_at"]
    assert index.claim_due_owners(now=clock[0] + 31) == []
    assert repo.get_job(job["job_id"])["event_source_state"]["event"]["pending"] == [incoming]
    clock[0] += 1
    assert repo.heartbeat_run(claim["run_id"], claim["claim_id"], lease_seconds=140, now=clock[0])
    assert index.next_due_at(repo.due_owner) == clock[0] + 140


def test_legacy_claim_clock_recomputes_static_due_on_first_renewal(scheduler_case, monkeypatch):
    restart, index, clock, _home = scheduler_case
    repo = restart()
    monkeypatch.setattr(schedule, "monitor_jitter_seconds", lambda *args, **kwargs: 20)
    repo.create_job(SchedulerJobCreateRequest(
        name="错峰监控", prompt="执行资产", thread_id="thread-1",
        schedule={"kind": "at", "at": 1000, "timezone": "UTC"},
        execution_target={"kind": "script", "asset_id": "monitor", "pinned_version": 1}, now=clock[0],
    ))
    other, _ = repo.create_job(SchedulerJobCreateRequest(
        name="另一条任务", prompt="确认状态", thread_id="thread-2",
        schedule={"kind": "at", "at": 950, "timezone": "UTC"}, now=clock[0],
    ))
    clock[0] = 950
    run, = repo.reserve_due_runs(now=clock[0])
    assert run["job_id"] == other["job_id"]
    claim = repo.claim_run(run["run_id"], lease_seconds=120, now=clock[0])
    old_source = repo._claim_store_generation()
    with closing(sqlite3.connect(repo._claim_clock.path, isolation_level=None)) as conn:
        conn.execute("UPDATE claim_clock_state SET source=?, static_due=1020 WHERE singleton=1", (old_source,))
    with closing(sqlite3.connect(index.path, isolation_level=None)) as conn:
        conn.execute("UPDATE scheduler_due_owners SET next_due_at=1020, updated_at=951")

    clock[0] = 952
    repo = restart()
    assert repo.heartbeat_run(run["run_id"], claim["claim_id"], lease_seconds=180, now=clock[0])
    assert index.next_due_at(repo.due_owner) == 1000
    assert repo.get_active_run(run["run_id"])["claim_expires_at"] == 1132
    with closing(sqlite3.connect(repo._claim_clock.path)) as conn:
        source, due = conn.execute("SELECT source, static_due FROM claim_clock_state").fetchone()
    assert source != old_source and due == 1000


def test_old_event_projection_defers_unreadable_owner_and_uses_same_pending_after_retry(scheduler_case, monkeypatch):
    restart, index, clock, home = scheduler_case
    repo = restart()
    job, _ = _event_monitor(repo, clock[0])
    clock[0] = 1000
    incoming = event()
    assert repo.accept_source_event(incoming, now=clock[0])["status"] == "accepted"
    with closing(sqlite3.connect(index.path, isolation_level=None)) as conn:
        conn.execute("UPDATE scheduler_due_owners SET next_due_at=1000, updated_at=1001")
    clock[0] = 1002

    with monkeypatch.context() as patch:
        def temporarily_unreadable(*args, **kwargs):
            raise PermissionError("调度账本暂不可读")

        patch.setattr(SchedulerRepository, "_load_store_from_bytes_unlocked", temporarily_unreadable)
        assert index.repair_due_projection_page(home, now=clock[0], limit=1, retry_delay=30, slice_seconds=1) == 1032
        assert index.next_due_at(repo.due_owner) == 1000
        clock[0] = 1031
        assert index.repair_due_projection_page(home, now=clock[0], limit=1, retry_delay=30, slice_seconds=1) == 1032

    clock[0] = 1032
    assert index.repair_due_projection_page(home, now=clock[0], limit=1, retry_delay=30, slice_seconds=1) is None
    assert index.next_due_at(repo.due_owner) == 1500
    assert repo.get_job(job["job_id"])["event_source_state"]["event"]["pending"] == [incoming]


@pytest.mark.parametrize("seconds", [300, 3600, 86400])
def test_monitor_does_not_wait_for_the_old_time_after_the_clock_moved_back(scheduler_case, seconds):
    restart, index, clock, home = scheduler_case
    clock[0] = 200_000.0
    repo = restart()
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="每分钟", prompt="看一次", thread_id="thread-1", now=clock[0],
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": clock[0], "timezone": "UTC"},
    ))
    clock[0] = repo.get_job(job["job_id"])["next_run_at"]
    run, = repo.reserve_due_runs(now=clock[0])
    claim = repo.claim_run(run["run_id"], lease_seconds=60, now=clock[0])
    repo.mark_run_running(run["run_id"], claim["claim_id"], now=clock[0])
    repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=clock[0]))
    assert index.claim_due_owners(now=clock[0] + 60)

    clock[0] -= seconds
    now = clock[0]
    assert index.repair_due_projection_page(home, now=now, limit=1, retry_delay=30, slice_seconds=5) is None
    due = repo.get_job(job["job_id"])["next_run_at"]
    assert now < due <= now + 60
    assert index.next_due_at(repo.due_owner) == due
    clock[0] = due
    assert len(index.claim_due_owners(now=due)) == 1
    run, = repo.reserve_due_runs(now=due)
    assert run["scheduled_for"] == due
    assert repo.get_job(job["job_id"])["next_run_at"] == due + 60
