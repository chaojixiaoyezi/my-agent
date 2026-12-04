"""调度状态与恢复合同的定向行为单测。"""

from types import SimpleNamespace

import pytest
from test_scheduler_service import _create, _setup

from agent_py_agent.agent.conversation.task_follow_up import FollowUpFacts
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService


def test_recover_published_wake_before_durable_attachment(tmp_path, monkeypatch):
    store, thread, repository = _setup(tmp_path)
    _create(repository, thread.thread_id, name="reuse published wake")
    service = SchedulerService(repository, conversation_store=store)

    def failed_attach(run_id, wake_signal_id):
        raise BlockingIOError("scheduler store lock busy")

    monkeypatch.setattr(repository, "attach_wake_signal", failed_attach)
    with pytest.raises(BlockingIOError):
        service.enqueue_ready_runs(now=1000)
    pending, = store.wakes.pending()
    assert service.claim_wake(pending, now=1001).status == "busy"
    reserved = repository.get_active_run(pending.root_task_id)
    assert reserved["dispatch_reserved"] and not reserved.get("dispatch_admitted")
    assert not reserved["wake_signal_id"]

    restarted = SchedulerRepository(repository.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    service = SchedulerService(restarted, conversation_store=store)
    assert service.enqueue_ready_runs(now=1002) == [pending.wake_signal_id]
    admitted = restarted.get_active_run(pending.root_task_id)
    assert admitted["dispatch_admitted"] and "dispatch_reserved" not in admitted
    assert admitted["wake_signal_id"] == pending.wake_signal_id
    assert service.claim_wake(pending, now=1003).claim is not None


@pytest.mark.parametrize(("policy", "expected"), [("backlog", 1600), ("skip", 2800), ("coalesce", 2200)])
def test_interval_overlap_policy_is_applied_in_terminal_commit(tmp_path, policy, expected):
    store, thread, repository = _setup(tmp_path)
    job = _create(repository, thread.thread_id, name="periodic singleflight")
    config = SimpleNamespace(scheduler_interval_overlap_policy=policy)
    service = SchedulerService(repository, conversation_store=store, cancel_retry_config_provider=lambda: config)
    service.enqueue_ready_runs(now=1000)
    wake, = store.wakes.pending()
    claim = service.claim_wake(wake, now=1001).claim
    repository.mark_run_running(claim.run_id, claim.claim_id, now=1001)

    assert service.enqueue_ready_runs(now=2210) == []
    service.finish(claim, status="done", now=2210)
    assert repository.get_job(job["job_id"])["next_run_at"] == expected


def test_deleted_waiting_requires_repeated_positive_absence(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler import active_run_closeout

    store, thread, repository = _setup(tmp_path)
    job = _create(repository, thread.thread_id, name="deleted job without task")
    run, = repository.reserve_due_runs(now=1000)
    claim = repository.claim_run(run["run_id"], lease_seconds=30, now=1001)
    repository.mark_run_running(run["run_id"], claim["claim_id"], now=1002)
    repository.park_run_waiting(run["run_id"], claim["claim_id"], now=1003)
    repository.delete_job(job["job_id"], expected_version=None, now=1010)
    facts = FollowUpFacts(unreadable=(("open_subagents", "database_busy"),))
    service = SchedulerService(repository, conversation_store=store,
                               follow_up=SimpleNamespace(grace_seconds=30, facts=lambda _query: facts))
    monkeypatch.setattr(active_run_closeout, "_waiting_pause_observed", lambda _now: False)
    interval = active_run_closeout._STALE_CHECK_INTERVAL_SECONDS
    assert service.reconcile_waiting_run(run["run_id"], now=1100) is None
    assert service.reconcile_waiting_run(run["run_id"], now=1100 + interval) is None
    facts = FollowUpFacts()
    assert service.reconcile_waiting_run(run["run_id"], now=1100 + 2 * interval) is None
    terminal = service.reconcile_waiting_run(run["run_id"], now=1100 + 3 * interval)
    assert terminal["status"] == "cancelled"
    assert terminal["error_code"] == "SCHEDULED_DELETED_JOB_TASK_ABSENT"
    assert repository.get_active_run(run["run_id"]) is None
    assert repository.history()[0][0]["run_id"] == run["run_id"]
