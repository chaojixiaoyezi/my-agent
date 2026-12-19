"""跨重启旧轮只结算一次，历史回填和失联的开工领取不能吞掉同户后续周期。"""
from __future__ import annotations

import json
import time

import pytest

from agent_py_agent.agent.scheduler import repository
from agent_py_agent.tests.test_scheduler_online_due import _register
from agent_py_agent.tests.test_scheduler_online_due import interval as interval
from agent_py_agent.tests.test_scheduler_prepare_progress import due_job as due_job


def _history(repo, template, pending):
    # 真实格式，未覆盖段超过拍内可直接核查的尾段。保留规范来源让调度拍自己追平。
    row = repository._terminal_misfire_run(template, scheduled_for=540, now=800)
    prefix = "srun_" + "f" * 32
    blob = (json.dumps({**row, "run_id": prefix}, sort_keys=True, ensure_ascii=False) + "\n").encode()
    with repo.history_path.open("ab") as out:
        for n in range(2048):
            out.write(blob.replace(prefix.encode(), f"srun_{n:032x}".encode()))
    if pending:
        assert not repo._history_index.checkpoint().complete
        assert repo.history_path.stat().st_size > repository._TICK_HISTORY_TAIL_MAX_BYTES
    else:
        assert repo._advance_history_index_slice(deadline=time.monotonic() + 20)["complete"]


def _advance(service, now, count=12):
    for _ in range(count):
        service.prepare_tick_slice(now=now, deadline=time.monotonic() + 1, limit=16, direct_history=True)


@pytest.mark.parametrize("pending", [False, True], ids=["covered", "backfill"])
@pytest.mark.parametrize("claimed", [False, True], ids=["queued", "interrupted"])
def test_expired_queue_accounts_for_the_offline_gap_once(interval, monkeypatch, pending, claimed):
    service, target = interval
    repo = service.repository
    key = target["job_id"]
    target = repo.update_job(key, expected_version=target["version"], now=960,
                             patch={"policy": {"queue_timeout_seconds": 10}})
    old, = repo.reserve_due_runs(now=1000)
    if claimed:
        claim = repo.claim_run(old["run_id"], now=1030, lease_seconds=30)
        repo.release_unstarted_claim(claim, now=3040, executor_live=True)
    remove = _register(repo, 3043, monkeypatch)
    try:
        clock = time.monotonic()
        monkeypatch.setattr(time, "monotonic", lambda: clock)
        _history(repo, target, pending)
        _advance(service, 3043)
        assert repo.get_active_run(old["run_id"]) is None
        rows, errors = repo.history(job_id=key, limit=5)
        assert not errors
        assert [(r["scheduled_for"], r["error_code"]) for r in rows if r["ended_at"] >= 1000] == [
            (1000, "SCHEDULER_QUEUE_EXPIRED")]
        fresh, = repo.queued_runs(now=3043)
        assert fresh["scheduled_for"] == 3040 and fresh["wake_signal_id"]
        assert repo.get_job(key)["next_run_at"] == 3160
    finally:
        remove()


@pytest.mark.parametrize("pending", [False, True], ids=["covered", "backfill"])
@pytest.mark.parametrize("original_wake", [False, True], ids=["retired", "pending"])
def test_before_start_dropped_lane_is_not_a_live_executor(interval, monkeypatch, pending, original_wake):
    from agent_py_agent.agent.concurrency import interrupt
    from agent_py_agent.agent.conversation import store_claims
    from agent_py_agent.agent.gateway_parts import daemon_metadata

    service, target = interval
    repo, store = service.repository, service.conversation_store
    clock = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: clock)
    service.enqueue_ready_runs(now=1000)
    wake, = store.wakes.pending()
    result = service.claim_wake(wake, lease_seconds=90, now=1001)
    assert result.status == "claimed", result.reason_code
    first = result.claim
    run_id = first.run_id
    assert first.run["queue_deadline_at"] == 0
    assert store.claims.acquire({"thread_id": wake.thread_id, "task_id": run_id, "reason": wake.reason,
                                 "lease_seconds": 90, "now": 1001})
    if not original_wake:
        store.wakes.mark_handled(wake.wake_signal_id, now=1002)
    repo.release_unstarted_claim(first.run, now=1090, executor_live=True)
    monkeypatch.setattr(repository, "_runner_liveness", lambda _: "alive")
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _: True)
    monkeypatch.setattr(store_claims, "_safe_process_identity_is_live", lambda _: True)
    monkeypatch.setattr(store_claims, "_is_current_process_identity", lambda _: True)
    _history(repo, target, pending)
    monkeypatch.setattr(interrupt, "is_interruptible_registered", lambda _: True)
    _advance(service, 1092)
    assert repo.get_active_run(run_id)["claim_id"] == first.claim_id
    monkeypatch.setattr(interrupt, "is_interruptible_registered", lambda _: False)
    _advance(service, 1093)
    if original_wake:
        returned = repo.get_active_run(run_id)
        assert returned["status"] == "queued" and returned["wake_signal_id"] == wake.wake_signal_id
        again = service.claim_wake(wake, lease_seconds=10, now=1094).claim
        assert again.run["claim_epoch"] == first.run["claim_epoch"] + 1
        _advance(service, 1105)
    assert repo.get_active_run(run_id) is None
    rows, errors = repo.history(job_id=target["job_id"], limit=2)
    assert not errors
    assert [(r["status"], r["error_code"]) for r in rows if r["run_id"] == run_id] == [
        ("failed", "SCHEDULER_START_TIMEOUT")]
    _advance(service, 1120)
    fresh, = repo.queued_runs(now=1120)
    assert fresh["scheduled_for"] == 1120 and fresh["wake_signal_id"]


@pytest.mark.parametrize("pending", [False, True], ids=["covered", "backfill"])
def test_due_after_backoff_behind_expired_queue(interval, monkeypatch, pending):
    """原队首的整账读取每次耗完分片。未占车道的另一作业在显式退避结束前后各检查一次。"""
    from agent_py_agent.agent.scheduler.policy import apply_run_policy
    from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_MS

    service, target = interval
    repo = service.repository
    target = repo.update_job(target["job_id"], expected_version=target["version"], now=960,
                             patch={"policy": {"queue_timeout_seconds": 10}})
    old, = repo.reserve_due_runs(now=1000)
    peer, _ = repo.create_job(repository.SchedulerJobCreateRequest(
        name="独立监控", prompt="合成检查", thread_id=target["thread_id"],
        schedule={"kind": "every", "anchor_at": 2320, "every_seconds": 120, "timezone": "UTC"},
        policy={"failure_backoff_seconds": 600}, misfire_grace_seconds=60, now=2200))
    key = peer["job_id"]
    with repo._mutation_scope() as (ledger, admission):
        job = ledger["jobs"][key]
        failed = {"status": "failed", "error_code": "SCRIPT_EXIT_NONZERO"}
        for _ in range(8):
            job = apply_run_policy(job, failed, now=2200)
        ledger["jobs"][key] = job
        repo._write_store_unlocked(ledger, admission)
    assert job["backoff_until"] == 79000 and job["next_run_at"] == 2320
    remove = _register(repo, 78990, monkeypatch)
    try:
        clock = [time.monotonic()]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        _history(repo, target, pending)
        read_clock = repo._with_claim_clock

        def expensive_read(store, **kwargs):
            result = read_clock(store, **kwargs)
            if not kwargs.get("readonly") and old["run_id"] in store["runs"]:
                clock[0] += STORAGE_LANE_SLICE_MS / 1000 + 0.01
            return result

        monkeypatch.setattr(repo, "_with_claim_clock", expensive_read)
        _advance(service, 78999)
        assert repo.get_job(key)["next_run_at"] == 2320
        _advance(service, 79003)
        assert repo.get_job(key)["next_run_at"] == 79120
        active, = [r for r in repo.queued_runs(now=79003) if r["job_id"] == key]
        assert active["scheduled_for"] == 79000 and active["wake_signal_id"]
        assert repo.get_active_run(old["run_id"]) is None
    finally:
        remove()
