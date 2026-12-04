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


def test_orphan_prepare_does_not_wait_and_coalesces_worker_admission(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import BoundedSemaphore, Event

    from agent_py_agent.agent.conversation import runtime

    scheduler = runtime._BackgroundSchedulerTickMixin()
    peer = runtime._BackgroundSchedulerTickMixin()
    started, release = Event(), Event()
    calls = []

    def slow_settle(owner_home, sweep, budget):
        calls.append((owner_home, sweep))
        started.set()
        assert release.wait(5)
        return runtime._OrphanReclaimSweep(sweep.now, None, ("next-attempt",))

    slot = BoundedSemaphore(1)
    monkeypatch.setattr(runtime, "_ORPHAN_RECLAIM_SLOT", slot)
    monkeypatch.setattr(runtime, "_run_orphan_reclaim_slice", slow_settle)
    with ThreadPoolExecutor(1) as worker:
        monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", lambda: worker)
        try:
            scheduler._advance_orphan_reclaim(tmp_path, now=1000, deadline=time.monotonic() + 3)
            assert started.wait(3)
            inflight = scheduler._orphan_reclaim_future
            scheduler._advance_orphan_reclaim(tmp_path, now=2000, deadline=time.monotonic() + 3)
            peer._advance_orphan_reclaim(tmp_path / "peer", now=2000, deadline=time.monotonic() + 3)
            assert scheduler._orphan_reclaim_future is inflight
            assert not hasattr(peer, "_orphan_reclaim_future")
            assert len(calls) == 1
        finally:
            release.set()
        inflight.result(3)
        assert slot.acquire(timeout=3)
        slot.release()
        scheduler._advance_orphan_reclaim(tmp_path, now=2001, deadline=time.monotonic() + 3)
        assert scheduler._orphan_reclaim_sweep.pending == ("next-attempt",)
        scheduler._advance_orphan_reclaim(tmp_path, now=2002, deadline=time.monotonic() + 3)
        scheduler._orphan_reclaim_future.result(3)
        assert calls[1][1].pending == ("next-attempt",)


def test_orphan_worker_retains_unsettled_page_tail(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import runtime
    from agent_py_agent.agent.runtime_db import repository

    (tmp_path / "runtime.db").touch()
    clock = [500.0]
    calls = []

    class Authority:
        def find_orphaned_attempts_page(self, *, now, after, limit, deadline):
            assert (now, after, deadline) == (1000, "", 501.0)
            assert limit >= 2
            return [{"attempt_id": "first"}, {"attempt_id": "second"}], None

        def reclaim_orphaned_attempt(self, attempt_id, *, operator, reason):
            calls.append(attempt_id)
            clock[0] += 2.0
            return {"reclaimed": True}

    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(repository, "RuntimeRepository", lambda path, *, existing_only: Authority())
    state = runtime._run_orphan_reclaim_slice(tmp_path, runtime._OrphanReclaimSweep(1000), 1.0)
    assert calls == ["first"]
    assert state == runtime._OrphanReclaimSweep(1000, None, ("second",))
    assert runtime._run_orphan_reclaim_slice(tmp_path, state, 1.0) is None
    assert calls == ["first", "second"]


def test_planning_observation_read_leaves_cold_index_for_maintenance(tmp_path):
    import time

    from agent_py_agent.agent.conversation.observation_index import ObservationIndexIncomplete
    from agent_py_agent.agent.conversation.runtime import _repair_observation_planning_page

    store, thread, _repository = _setup(tmp_path)
    event = store.observations.append({
        "thread_id": thread.thread_id, "event_type": "manual_wake", "summary": "observation",
        "requires_main_agent": True,
    })
    index = store.observations._index
    assert not index.path.exists()
    with pytest.raises(ObservationIndexIncomplete):
        store.observations.planning_pending_page(limit=2, deadline=time.monotonic() + 2)
    assert not index.path.exists()

    _repair_observation_planning_page(store.observations, None)
    rows, cursor = store.observations.planning_pending_page(limit=2, deadline=time.monotonic() + 2)
    assert [row.observation_id for row in rows] == [event.observation_id]
    assert cursor is None


def test_slow_scheduler_stages_correlate_without_logging_raw_identity(tmp_path, caplog):
    import hashlib
    import time

    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
    from agent_py_agent.agent.scheduler.schedule import scheduler_due_owner_key

    store, thread, repository = _setup(tmp_path)
    job = _create(repository, thread.thread_id, name="private-scheduler-note")
    config = SimpleNamespace(gateway_submission_timeout_cap_seconds=1)
    service = SchedulerService(repository, conversation_store=store, cancel_retry_config_provider=lambda: config)
    due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    due_index.publish_due(repository.due_owner, 1000, now=900)
    assert len(due_index.claim_due_owners(now=1010, slow_seconds=1)) == 1
    for _ in range(16):
        service.prepare_tick_slice(now=1010, deadline=time.monotonic() + 1, limit=16, notify=lambda: None)
        if signals := store.wakes.pending():
            run = repository.get_active_run(signals[0].root_task_id)
            if run is not None and run.get("wake_signal_id"):
                break
    else:
        pytest.fail("scheduler wake was not bound")
    assert service.claim_wake(signals[0], now=1011).claim is not None
    logs = [row.message for row in caplog.records if row.name == "agent.scheduler.latency"]
    owner_ref = hashlib.sha256(str(scheduler_due_owner_key(repository.due_owner)).encode()).hexdigest()[:16]
    assert any("stage=owner_due_claim" in row for row in logs)
    assert any("stage=reserve" in row and "age_ms=10000" in row for row in logs)
    assert any("stage=claim" in row and "wake_bound=True" in row for row in logs)
    assert all(f"owner_ref={owner_ref}" in row for row in logs)
    assert all(job["job_id"] not in row and run["run_id"] not in row and job["name"] not in row for row in logs)
