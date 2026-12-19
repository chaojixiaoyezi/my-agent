"""派发切片中断后，未准入的超时轮次不能永久占住同一车道和全局唤醒。"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler import SchedulerDueIndex, SchedulerRepository
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, _dispatch_queued_runs
from agent_py_agent.agent.scheduler.repository import (
    SchedulerTickBudgetExhausted,
    _check_scheduler_write_budget,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.tests.test_scheduler_policy import _job


def _case(tmp_path, provider):
    local = provider == "local"
    index = SchedulerDueIndex(tmp_path / "global_index" / "scheduler_due.sqlite3")
    repo = SchedulerRepository(
        tmp_path / "scheduler", owner_provider=provider, owner_kind="main" if local else "user",
        owner_id="local/main" if local else "providers/feishu/users/sample",
        due_owner_id="main" if local else "sample", due_index=index,
    )
    service = SchedulerService(repo, conversation_store=ConversationStore(tmp_path / "conversations"))
    job = _job(repo, "test-thread", {"queue_timeout_seconds": 10})
    run, = repo.reserve_due_runs(now=1000)
    assert run["queue_deadline_at"] == 1010
    return service, job, run


def _recover(repo, now, paged):
    page = SchedulerTickPage(time.monotonic() + 10, 16) if paged else None
    return repo.recover_interrupted_executions(now=now, page=page)


@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.parametrize("paged", [True, False])
@pytest.mark.parametrize("checked", [False, True])
def test_expiry_interrupted_between_claim_and_finish(tmp_path, monkeypatch, provider, paged, checked):
    service, job, run = _case(tmp_path, provider)
    repo, key = service.repository, run["run_id"]
    index = repo.due_index

    def exhaust_slice(run_id, claim_id, result):
        assert run_id == key and result.error_code == "SCHEDULER_QUEUE_EXPIRED"
        _check_scheduler_write_budget(0)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "finish_run", exhaust_slice)
        with pytest.raises(SchedulerTickBudgetExhausted):
            _dispatch_queued_runs(service, now=1030, limit=1, page=SchedulerTickPage(time.monotonic() + 10, 16))
    claim = repo.get_active_run(key)
    assert claim["status"] == "claimed" and not claim["wake_signal_id"] and not claim["started_at"]
    assert index.next_due_at(repo.due_owner) == claim["claim_expires_at"] == 1060
    assert _recover(repo, 1059, paged) == []
    now = 1061
    if checked:
        now = 3100
        repo.release_unstarted_claim(claim, now=now - 1, executor_live=True)
        assert repo.get_active_run(key)["start_check_at"] > now
    assert [row.next_due_at for row in index.claim_due_owners(now=now)] == [1060]
    recovered = _recover(repo, now, paged)
    assert repo.reserve_due_runs(now=now) == []
    assert index.claim_due_owners(now=now + 30) == []
    assert recovered == [key] and repo.get_active_run(key) is None
    assert _recover(repo, now + 31, paged) == []
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors
    terminal, = [row for row in rows if row["run_id"] == key]
    assert (terminal["status"], terminal["error_code"], terminal["claim_epoch"], terminal["started_at"]) == (
        "skipped", "SCHEDULER_QUEUE_EXPIRED", claim["claim_epoch"], 0)
    assert not service.conversation_store.wakes.pending()
    due = repo.get_job(job["job_id"])["next_run_at"]
    assert index.next_due_at(repo.due_owner) == due > now + 30
    assert [row.next_due_at for row in index.claim_due_owners(now=due)] == [due]
    successor, = repo.reserve_due_runs(now=due)
    assert successor["run_id"] != key and successor["scheduled_for"] == due


@pytest.mark.parametrize("state", ["reserved", "bound", "started", "renewed", "on_time"])
@pytest.mark.parametrize("paged", [True, False])
def test_expiry_recovery_respects_execution_and_lease_evidence(tmp_path, state, paged):
    service, _, run = _case(tmp_path, "feishu")
    repo, key = service.repository, run["run_id"]
    if state == "reserved":
        assert repo.admit_run_dispatch(key, now=1001)
    if state == "bound":
        repo.attach_wake_signal(key, "test-wake")
    claim = repo.claim_run(key, now=1002 if state == "on_time" else 1030, lease_seconds=30)
    if state == "started":
        repo.mark_run_running(key, claim["claim_id"], now=1031)
    if state == "renewed":
        assert repo.heartbeat_run(key, claim["claim_id"], lease_seconds=300, now=1032)
    before = repo.get_active_run(key)
    assert _recover(repo, 1061, paged) == []
    assert repo.get_active_run(key) == before
    assert repo.history() == ([], [])


def test_committed_terminal_wins_if_store_write_was_interrupted(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler import recovery, repository

    service, job, run = _case(tmp_path, "local")
    repo, key = service.repository, run["run_id"]
    claim = repo.claim_run(key, now=1030, lease_seconds=30)

    def interrupt(path, text):
        assert path == repo.store_path
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(repository, "write_text_file_atomic_unlocked", interrupt)
        with pytest.raises(InterruptedError):
            repo.finish_run(key, claim["claim_id"], repository.SchedulerRunFinish(
                status="failed", error_code="SCHEDULER_THREAD_UNAVAILABLE", now=1031))
    # 直通恢复入口锁外预查后，另一个写者可能只来得及提交历史。
    assert recovery.recover_runs(repo, current=1061) == [key]
    assert repo.get_active_run(key) is None
    assert repo.get_job(job["job_id"])["last_run_status"] == "failed"
    records, errors = repo.history(job_id=job["job_id"])
    assert not errors and [(row["status"], row["ended_at"]) for row in records] == [("failed", 1031)]


def test_renewal_between_observation_and_commit_revokes_the_expiry_draft(tmp_path, monkeypatch):
    service, _, run = _case(tmp_path, "feishu")
    repo, key = service.repository, run["run_id"]
    claim = repo.claim_run(key, now=1030, lease_seconds=30)
    prove = repo._prove_new_history_rows

    def renew(records):
        proof = prove(records)
        assert repo.heartbeat_run(key, claim["claim_id"], lease_seconds=300, now=1061)
        return proof

    monkeypatch.setattr(repo, "_prove_new_history_rows", renew)
    assert _recover(repo, 1061, True) == []
    assert repo.get_active_run(key)["claim_expires_at"] == 1361
    assert repo.history() == ([], [])


@pytest.mark.parametrize("paged", [True, False])
@pytest.mark.parametrize("timeout", [0, 10])
def test_retired_subscription_keeps_dispatch_precedence_after_interruption(tmp_path, monkeypatch, paged, timeout):
    from agent_py_agent.tests.test_scheduler_event_sources import create, event, repository

    repo = repository(tmp_path)
    service = SchedulerService(repo, conversation_store=ConversationStore(tmp_path / "conversations"))
    job = create(repo)
    job_id = job["job_id"]
    repo.update_job(job_id, patch={"policy": {"queue_timeout_seconds": timeout}},
                    expected_version=job["version"], now=910)
    repo.accept_source_event(event(), now=1000)
    run, = repo.reserve_event_runs(now=1000)
    repo.update_job(job_id, patch={"prompt": "切换订阅代次"}, expected_version=repo.get_job(job_id)["version"], now=1002)
    assert not repo.event_run_is_current(run)

    def interrupt(run_id, claim_id, result):
        assert (result.status, result.error_code) == ("cancelled", "EVENT_SOURCE_RETIRED")
        _check_scheduler_write_budget(0)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "finish_run", interrupt)
        with pytest.raises(SchedulerTickBudgetExhausted):
            _dispatch_queued_runs(service, now=1030, limit=1, page=SchedulerTickPage(time.monotonic() + 10, 16))
    assert _recover(repo, 1061, paged) == [run["run_id"]]
    records, errors = repo.history(job_id=job_id)
    assert not errors and [(r["status"], r["error_code"]) for r in records] == [("cancelled", "EVENT_SOURCE_RETIRED")]
