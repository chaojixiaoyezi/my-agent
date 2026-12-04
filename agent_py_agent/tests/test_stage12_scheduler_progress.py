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


def test_process_completion_slice_keeps_unconsumed_authority_after_deadline(tmp_path, monkeypatch):
    import time

    from test_process_completion_events import _fixture

    from agent_py_agent.agent.conversation import process_events

    agent, _params, authority = _fixture(tmp_path, managed=True)
    deadline = time.monotonic() + 20
    clock = [deadline - 1]
    monkeypatch.setattr(process_events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    read_candidate = type(authority).completion_candidate

    def slow_candidate(store, session_id):
        candidate = read_candidate(store, session_id)
        clock[0] = deadline
        return candidate

    monkeypatch.setattr(type(authority), "completion_candidate", slow_candidate)
    assert process_events.reconcile_process_completions(agent, deadline=deadline) == 0
    assert not agent.conversation_store.wakes.pending()
    assert list(agent._process_completion_sweep.names) == ["bg-test-notice.json"]

    monkeypatch.setattr(type(authority), "completion_candidate", read_candidate)
    clock[0] = deadline - 1
    assert process_events.reconcile_process_completions(agent, deadline=deadline) == 1
    wake, = agent.conversation_store.wakes.pending()
    assert authority.load("bg-test-notice").record["completion_notice_id"] == wake.wake_signal_id


def test_learning_repair_keeps_page_items_after_deadline(tmp_path, monkeypatch):
    import json
    import time

    from agent_py_agent.agent.conversation import session_tasks

    store, _thread, _repository = _setup(tmp_path)
    host = SimpleNamespace(conversation_store=store, subagents=SimpleNamespace(runtime_db=object()))
    for task_id in ("first", "second"):
        task = session_tasks.SessionTask(task_id, "sender", "target", "test", status="done",
                                        metadata={"task_learning_enqueue": {"status": "pending"}})
        store.session_tasks._path(task_id).write_text(json.dumps(task.to_dict()))
    deadline = time.monotonic() + 20
    clock = [deadline - 1]
    calls = []

    def repair(_host, task_id, *, deadline):
        calls.append(task_id)
        clock[0] = deadline

    monkeypatch.setattr(session_tasks, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(session_tasks, "repair_completed_task_learning_wake", repair)
    session_tasks.repair_pending_completed_task_learning_wakes(host, deadline=deadline)
    assert len(calls) == 1
    rest, = host._completion_repair_pending
    clock[0] = deadline - 1
    session_tasks.repair_pending_completed_task_learning_wakes(host, deadline=deadline)
    assert len(calls) == 2 and calls[-1] == rest.task_id and calls[0] != rest.task_id
    assert not host._completion_repair_pending


def test_learning_queue_repair_does_not_wait_for_held_state(tmp_path):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.capability.skill_learning_store import SkillLearningStore
    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaUnavailable

    owner = tmp_path / "owner"
    owner.mkdir()
    store = SkillLearningStore(owner / "data" / "skill_learning", owner / "skills")
    entered, release = Event(), Event()

    def hold():
        with locked_json_path(store.directory / ".state"):
            entered.set()
            assert release.wait(5)

    with ThreadPoolExecutor(1) as worker:
        future = worker.submit(hold)
        try:
            assert entered.wait(5)
            with pytest.raises((BlockingIOError, OwnerQuotaUnavailable)):
                store.enqueue({"request_key": "0" * 16}, deadline=time.monotonic() + 0.04)
            assert not store.has_requests()
        finally:
            release.set()
        future.result(5)
