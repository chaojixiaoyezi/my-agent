"""调度状态与恢复合同的定向行为单测。"""

from collections import OrderedDict
from types import SimpleNamespace

import pytest
from test_scheduler_service import _create, _setup

from agent_py_agent.agent.conversation.task_follow_up import FollowUpFacts
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock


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


@pytest.mark.parametrize(("policy", "expected", "resume_at", "expected_wake", "next_slot"), [
    ("backlog", 1600, 2751, False, 2800),
    ("skip", 2800, 2751, False, 2800),
    ("coalesce", 2200, 2751, True, 2800),
    ("coalesce", 2200, 3051, False, 3400),
])
def test_interval_overlap_policy_is_applied_in_terminal_commit(tmp_path, policy, expected, resume_at,
                                                               expected_wake, next_slot):
    store, thread, repository = _setup(tmp_path)
    job, _ = repository.create_job(SchedulerJobCreateRequest(
        name="periodic singleflight", prompt="run periodic task", thread_id=thread.thread_id,
        source_task_id="", source_request_id="singleflight overlap", now=900,
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"},
    ))
    assert job["misfire_grace_seconds"] == 300
    config = SimpleNamespace(scheduler_interval_overlap_policy=policy)
    service = SchedulerService(repository, conversation_store=store, cancel_retry_config_provider=lambda: config)
    service.enqueue_ready_runs(now=1000)
    wake, = store.wakes.pending()
    claim = service.claim_wake(wake, now=1001).claim
    repository.mark_run_running(claim.run_id, claim.claim_id, now=1001)

    assert service.enqueue_ready_runs(now=2750) == []
    service.finish(claim, status="done", now=2750)
    assert repository.get_job(job["job_id"])["next_run_at"] == expected

    restarted = SchedulerRepository(repository.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    service = SchedulerService(restarted, conversation_store=store, cancel_retry_config_provider=lambda: config)
    wake_ids = service.enqueue_ready_runs(now=resume_at)
    if expected_wake:
        wake_id, = wake_ids
        pending, = [signal for signal in store.wakes.pending() if signal.wake_signal_id == wake_id]
        run = restarted.get_active_run(pending.root_task_id)
        assert run["scheduled_for"] == 2200 and run["wake_signal_id"] == wake_id
    else:
        assert wake_ids == []
    before = {signal.wake_signal_id for signal in store.wakes.pending()}
    assert set(service.enqueue_ready_runs(now=resume_at + 1)) <= set(wake_ids)
    assert {signal.wake_signal_id for signal in store.wakes.pending()} == before
    current = restarted.get_job(job["job_id"])
    assert current["next_run_at"] == next_slot and "coalesced_occurrences" not in current


@pytest.mark.parametrize(("misfire", "policy", "finished", "pending_slot"), [
    # 普通 skip 的排队轮覆盖开工前和执行中的到期时点，重启也不能重放。
    ("skip", "coalesce", 1185, 1240),
    ("skip", "coalesce", 1075, 1120),
    ("skip", "skip", 1185, 1240),
    ("skip", "backlog", 1185, 1240),
    # 显式补跑仍按原策略保留最近的重叠时点。
    ("coalesce", "coalesce", 1185, 1180),
    ("coalesce", "coalesce", 1075, 1060),
    ("coalesce", "skip", 1185, 1060),
    ("coalesce", "backlog", 1185, 1060),
])
def test_interval_coalesce_uses_newest_slot_inside_actual_execution(tmp_path, misfire, policy, finished, pending_slot):
    store, thread, repository = _setup(tmp_path)
    job, _ = repository.create_job(SchedulerJobCreateRequest(
        name="delayed periodic start", prompt="run periodic task", thread_id=thread.thread_id,
        policy={"misfire": misfire},
        source_task_id="", source_request_id="delayed periodic overlap", now=900,
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000, "timezone": "UTC"},
    ))
    config = SimpleNamespace(scheduler_interval_overlap_policy=policy)
    service = SchedulerService(repository, conversation_store=store, cancel_retry_config_provider=lambda: config)
    service.enqueue_ready_runs(now=1000)
    wake, = store.wakes.pending()
    assert repository.get_job(job["job_id"])["next_run_at"] == 1060
    claim = service.claim_wake(wake, now=1069).claim
    repository.mark_run_running(claim.run_id, claim.claim_id, now=1070)
    assert service.enqueue_ready_runs(now=finished) == []
    service.finish(claim, status="done", now=finished)
    assert repository.get_job(job["job_id"])["next_run_at"] == pending_slot

    restarted = SchedulerRepository(repository.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    if misfire == "skip":
        assert restarted.reserve_due_runs(now=finished + .1) == []
    if pending_slot == 1180:
        service = SchedulerService(restarted, conversation_store=store, cancel_retry_config_provider=lambda: config)
        wake_id, = service.enqueue_ready_runs(now=1186)
        pending, = [signal for signal in store.wakes.pending() if signal.wake_signal_id == wake_id]
        run = restarted.get_active_run(pending.root_task_id)
        assert run["scheduled_for"] == 1180 and run["wake_signal_id"] == wake_id
        assert set(service.enqueue_ready_runs(now=1187)) <= {wake_id}
        current = restarted.get_job(job["job_id"])
        assert current["next_run_at"] == 1240 and "coalesced_occurrences" not in current
    else:
        assert "coalesced_occurrences" not in restarted.get_job(job["job_id"])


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

    agent, _params, authority = _fixture(tmp_path)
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
    # 此用例只验证已读页的消费续点。先独立建立两条欠账的原索引。
    assert len(store.session_tasks.pending_learning_page()["items"]) == 2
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


def test_dispatch_context_uses_canonical_leaf_without_unrelated_asset_gate(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.assets import asset_root_lock
    from agent_py_agent.agent.assets.workspace_assets import _canonical_locks
    from agent_py_agent.agent.common.json_io import (
        locked_json_path,
        write_json_file_atomic_unlocked,
    )
    from agent_py_agent.agent.scheduler import repository as scheduler_repository
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerStateError,
        SchedulerStoreBusyError,
        scheduler_tick_deadline,
    )

    store, thread, _ = _setup(tmp_path)
    home = tmp_path / "owner"
    repository = SchedulerRepository(home / "data" / "scheduler", owner_provider="feishu",
                                     owner_kind="user", owner_id="user-1")
    SchedulerService(repository, conversation_store=store)
    first = _create(repository, thread.thread_id, name="independent asset gate")
    second = _create(repository, thread.thread_id, name="competing leaf publisher")
    runs = {run["job_id"]: run for run in repository.reserve_due_runs(now=1000)}
    jobs = {job["job_id"]: repository.get_job(job["job_id"]) for job in (first, second)}
    state = Event()
    release = Event()

    def hold_gate():
        with asset_root_lock(home):
            state.set()
            assert release.wait(5)

    def update_job():
        with asset_root_lock(home), _canonical_locks(home, [("data", "scheduler", "store.json")]):
            state.set()
            assert release.wait(5)
            payload = repository._load_store_unlocked(recover=False)
            updated = payload["jobs"][second["job_id"]]
            updated["version"] += 1
            write_json_file_atomic_unlocked(repository.store_path, payload)

    def prepare(job):
        job_id = job["job_id"]
        run = runs[job_id]
        return repository.prepare_run_context(
            run["run_id"], {"frozen": True}, expected_queued=run, expected_job=jobs[job_id],
        )

    with ThreadPoolExecutor(1) as workers:
        held = workers.submit(hold_gate)
        try:
            assert state.wait(3)
            with scheduler_tick_deadline(time.monotonic() + 1):
                assert prepare(first)["execution_context"] == {"frozen": True}
        finally:
            release.set()
        held.result(3)
        journal = home / ".asset-batch.json"
        journal.write_text("{}")
        try:
            with pytest.raises(SchedulerStateError) as error:
                with scheduler_tick_deadline(time.monotonic() + 1):
                    prepare(second)
            assert error.value.error_code == "SCHEDULER_ASSET_RECOVERY_REQUIRED"
        finally:
            journal.unlink()
        state.clear()
        release.clear()
        writer = workers.submit(update_job)
        try:
            assert state.wait(3)
            deadline = time.monotonic() + 5

            def try_held_leaf(path, *, deadline_s):
                assert path == repository.store_path and deadline_s == deadline
                # 在真实叶锁上立即试锁，避免依赖宿主能在几十毫秒内到达取锁点。
                return locked_json_path(path, blocking=False)

            with monkeypatch.context() as contention:
                contention.setattr(scheduler_repository, "locked_json_path", try_held_leaf)
                with pytest.raises(SchedulerStoreBusyError) as error, scheduler_tick_deadline(deadline):
                    prepare(second)
            assert error.value.details["lock_kind"] == "scheduler_store_leaf"
        finally:
            release.set()
        writer.result(3)

    with scheduler_tick_deadline(time.monotonic() + 1):
        assert prepare(second) is None
    assert repository.get_active_run(runs[second["job_id"]]["run_id"]).get("execution_context") is None


def test_expired_dispatch_budget_preserves_cursor_without_lock_backoff(tmp_path, monkeypatch, caplog):
    import time

    from agent_py_agent.agent.scheduler import dispatch
    from agent_py_agent.agent.scheduler.repository import scheduler_tick_deadline

    _, _, repository = _setup(tmp_path)
    service = SchedulerService(repository, conversation_store=SimpleNamespace())
    progress = service._tick_progress
    progress.phase = 7  # dispatch 配置中的原有相位
    marker = object()

    def expired(_service, *, now, limit, page):
        page.after = marker
        with scheduler_tick_deadline(time.monotonic()):
            with repository._owned_store_write(asset_lock=False):
                pytest.fail("expired write admitted")

    monkeypatch.setattr(dispatch, "_dispatch_queued_runs", expired)
    service.prepare_tick_slice(now=1000, deadline=time.monotonic() + 1, limit=16, notify=lambda: None)
    assert progress.after["dispatch"] is marker
    assert progress.phase == 7 and not progress._phase_waits
    assert "SCHEDULER_TICK_HELD" not in caplog.text


def test_due_projection_contention_blocks_reservation_but_not_dispatch_metadata(tmp_path):
    import sqlite3
    import time
    from contextlib import closing

    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerStoreBusyError,
        scheduler_tick_deadline,
    )

    store, thread, repository = _setup(tmp_path)
    due = repository.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    _create(repository, thread.thread_id, name="due sqlite contention")
    before = repository.store_path.read_bytes()
    projection_before = due.next_due_at(repository.due_owner)
    with closing(sqlite3.connect(due.path, timeout=0, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        try:
            with scheduler_tick_deadline(started + 0.15):
                with pytest.raises(SchedulerStoreBusyError) as error:
                    repository.reserve_due_runs(now=1000)
            assert time.monotonic() - started < 1.0
            assert error.value.details["lock_kind"] == "due_projection_sqlite"
            assert repository.store_path.read_bytes() == before
            assert due.next_due_at(repository.due_owner) == projection_before
        finally:
            writer.rollback()

    with scheduler_tick_deadline(time.monotonic() + 1):
        run, = repository.reserve_due_runs(now=1000)
    projection_before = due.next_due_at(repository.due_owner)

    service = SchedulerService(repository, conversation_store=store)
    with closing(sqlite3.connect(due.path, timeout=0, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            for _ in range(16):
                service.prepare_tick_slice(now=1002, deadline=time.monotonic() + 1, limit=16, notify=lambda: None)
                row = repository.get_active_run(run["run_id"])
                if row["wake_signal_id"]:
                    break
            else:
                pytest.fail("metadata-only changes did not attach the original queued run")
            assert due.next_due_at(repository.due_owner) == projection_before
        finally:
            writer.rollback()
    wake, = store.wakes.pending()
    assert wake.root_task_id == run["run_id"] and wake.wake_signal_id == row["wake_signal_id"]


def test_prepared_due_projection_expiry_resumes_original_reservation(tmp_path, monkeypatch, caplog):
    import time

    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

    store, thread, repository = _setup(tmp_path)
    due = repository.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    _create(repository, thread.thread_id, name="prepared due projection")
    before = repository.store_path.read_bytes()
    service = SchedulerService(repository, conversation_store=store)
    original_connect = due._connect
    clock = [time.monotonic()]
    interrupted = []

    def connect(*, deadline=None):
        if deadline is not None and not interrupted:
            interrupted.append(deadline)
            clock[0] = deadline
        return original_connect(deadline=deadline)

    with monkeypatch.context() as expired:
        expired.setattr(time, "monotonic", lambda: clock[0])
        expired.setattr(due, "_connect", connect)
        service.prepare_tick_slice(now=1000, deadline=clock[0] + 1, limit=16, notify=lambda: None)

    assert interrupted and repository.store_path.read_bytes() == before
    assert due.next_due_at(repository.due_owner) == 1000
    progress = service._tick_progress
    reserved, = progress.after["due"].draft.reserved
    assert progress.phase == 5 and not progress._phase_waits
    assert "SCHEDULER_TICK_HELD" not in caplog.text

    for _ in range(16):
        service.prepare_tick_slice(now=1000, deadline=time.monotonic() + 1, limit=16, notify=lambda: None)
        wake = next(iter(store.wakes.pending()), None)
        if wake and repository.get_active_run(reserved["run_id"])["wake_signal_id"]:
            break
    else:
        pytest.fail("original reservation did not resume")
    assert wake.root_task_id == reserved["run_id"]


@pytest.mark.parametrize(("rebuild", "lease_seconds"), [(False, 30), (True, 30), (False, 5)])
def test_heartbeat_due_writer_cannot_hold_owner_ledger_indefinitely(tmp_path, monkeypatch, rebuild, lease_seconds,
                                                                    product_clock):
    import sqlite3
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event

    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex, SchedulerDueIndexError
    from agent_py_agent.agent.scheduler.repository import scheduler_tick_deadline

    _, thread, repository = _setup(tmp_path)
    due = repository.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    _create(repository, thread.thread_id, name="running heartbeat")
    _create(repository, thread.thread_id, name="competing dispatch")
    first, second = repository.reserve_due_runs(now=1000)
    claim = repository.claim_run(first["run_id"], lease_seconds=30, now=1001)
    repository.mark_run_running(first["run_id"], claim["claim_id"], now=1001)
    # 把第二条留到领取以后，避免无关排队项抢占此处的全局到期最小值。
    with repository._mutation_scope() as (state, admission):
        state["runs"][second["run_id"]]["dispatch_after"] = 1200
        repository._write_store_unlocked(state, admission)
    second = repository.get_active_run(second["run_id"])
    if rebuild:
        with closing(sqlite3.connect(repository._claim_clock.path)) as clock, clock:
            clock.execute("UPDATE claim_clock_state SET source='old-source'")
    assert due.next_due_at(repository.due_owner) == 1031
    entered = Event()
    before_commit = rebuild or lease_seconds == 5
    publish_name = "publish_due" if before_commit else "publish_later_due"
    publish = getattr(due, publish_name)

    def observe_publish(*args, **kwargs):
        entered.set()
        return publish(*args, **kwargs)

    monkeypatch.setattr(due, publish_name, observe_publish)
    with ThreadPoolExecutor(1) as workers, closing(sqlite3.connect(due.path, timeout=0, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        renew = workers.submit(repository.heartbeat_run, first["run_id"], claim["claim_id"],
                               lease_seconds=lease_seconds, now=1010)
        try:
            entered.wait()
            with scheduler_tick_deadline(time.monotonic() + 1):
                assert repository.admit_run_dispatch(second["run_id"], now=1010, expected_queued=second)
            if before_commit:
                with pytest.raises(SchedulerDueIndexError):
                    renew.result()
            else:
                assert renew.result() is True
            assert due.next_due_at(repository.due_owner) == 1031
        finally:
            writer.rollback()
    assert repository.get_active_run(first["run_id"])["claim_expires_at"] == (1031 if before_commit else 1040)
    hints = []
    remove_listener = due.add_due_listener(lambda _owner, next_due, _revision: hints.append(next_due))
    try:
        assert repository.heartbeat_run(first["run_id"], claim["claim_id"], lease_seconds=lease_seconds, now=1011)
        assert due.next_due_at(repository.due_owner) == 1011 + lease_seconds
        assert hints[-1] == 1011 + lease_seconds
    finally:
        remove_listener()


def test_heartbeat_later_projection_runs_after_slow_commit_without_owner_lock(tmp_path, monkeypatch, caplog):
    import time
    from contextlib import contextmanager

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

    _, thread, repository = _setup(tmp_path)
    due = repository.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    _create(repository, thread.thread_id, name="running heartbeat")
    run, = repository.reserve_due_runs(now=1000)
    claim = repository.claim_run(run["run_id"], lease_seconds=30, now=1001)
    repository.mark_run_running(run["run_id"], claim["claim_id"], now=1001)
    assert due.next_due_at(repository.due_owner) == 1031

    wall = time.monotonic
    elapsed = 0.0
    original_scope = repository._claim_clock.write_scope
    publish = due.publish_later_due
    refreshed = []

    class SlowCommit:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def commit(self):
            nonlocal elapsed
            self.connection.commit()
            elapsed += 1.0

    @contextmanager
    def slow_scope():
        with original_scope() as connection:
            yield SlowCommit(connection)

    def check_scope(*args, **kwargs):
        assert kwargs["deadline"] > time.monotonic()
        with locked_json_path(repository.store_path, blocking=False):
            result = publish(*args, **kwargs)
        refreshed.append(result)
        return result

    monkeypatch.setattr(repository._claim_clock, "write_scope", slow_scope)
    monkeypatch.setattr(time, "monotonic", lambda: wall() + elapsed)
    monkeypatch.setattr(due, "publish_later_due", check_scope)
    assert repository.heartbeat_run(run["run_id"], claim["claim_id"], lease_seconds=30, now=1010)
    assert repository.get_active_run(run["run_id"])["claim_expires_at"] == 1040
    assert due.next_due_at(repository.due_owner) == 1040
    assert refreshed == [True]
    assert "SCHEDULER_CLAIM_DUE_PUBLISH_DEFERRED" not in caplog.text


def test_later_due_projection_cannot_overwrite_newer_deadline_or_recreate_deleted_row(tmp_path):
    import time

    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

    _, _, repository = _setup(tmp_path)
    due = SchedulerDueIndex(tmp_path / "due.sqlite3")
    owner = repository.due_owner
    due.publish_due(owner, 1000, now=10)
    assert due.publish_later_due(owner, 1100, confirmed_at=11, deadline=time.monotonic() + 1)
    due.publish_due(owner, 950, now=13)
    assert not due.publish_later_due(owner, 1150, confirmed_at=12, deadline=time.monotonic() + 1)
    assert due.next_due_at(owner) == 950
    due.publish_due(owner, 0, now=14)
    assert not due.publish_later_due(owner, 1150, confirmed_at=12, deadline=time.monotonic() + 1)
    assert due.next_due_at(owner) is None


def test_gateway_learning_repair_does_not_block_other_owner_and_keeps_wake(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from test_skill_learning_integration import _completed_learning_host

    from agent_py_agent.agent.conversation import runtime, session_tasks
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor

    class LearningScheduler(runtime._BackgroundSchedulerThreadLaneMixin):
        pass

    _, host, completion = _completed_learning_host(tmp_path / "learning")
    store = host.conversation_store.session_tasks
    task = store.require(completion.task_id)
    old_wake = task.metadata["task_learning_wake_id"]
    session_tasks._write_completion_metadata(
        host, task, lambda row: {k: v for k, v in row.metadata.items() if k != "task_learning_wake_id"},
    )
    scheduler = LearningScheduler()
    scheduler.runtime = SimpleNamespace(agent=host)
    scheduler.store = host.conversation_store
    supervisor = _BackgroundMainSupervisor.__new__(_BackgroundMainSupervisor)
    supervisor._base_agent = object()
    supervisor._learning_repair_future = None
    supervisor._learning_repair_scheduler = None
    supervisor._learning_repair_pending = OrderedDict()
    supervisor._shutdown_control = BackgroundShutdown()
    pins = []

    @contextmanager
    def pin(agent, *, touch):
        assert agent is host and touch is False
        pins.append(agent)
        try:
            yield agent
        finally:
            pins.pop()

    supervisor._owner_pool = SimpleNamespace(hard_agents=lambda: [host], pin=pin)
    scheduler._gateway_submit_learning_repair = supervisor._submit_learning_repair
    unrelated_store, thread, repository = _setup(tmp_path / "unrelated")
    _create(repository, thread.thread_id, name="unrelated due work")
    other = SchedulerService(repository, conversation_store=unrelated_store)
    page = store.pending_learning_page
    entered, release = Event(), Event()
    calls = []

    def slow_page(**options):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return page(**options)

    monkeypatch.setattr(store, "pending_learning_page", slow_page)
    with ThreadPoolExecutor(1) as executor:
        monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", lambda: executor)
        try:
            scheduler._repair_completed_task_learning_wakes(deadline=time.monotonic() + 1)
            future = supervisor._learning_repair_future
            assert entered.wait(3) and pins == [host]
            supervisor._submit_learning_repair(scheduler, deadline=time.monotonic() + 1)
            assert supervisor._learning_repair_future is future and calls == [1]
            assert len(other.enqueue_ready_runs(now=1000)) == 1
            assert not future.done()
        finally:
            release.set()
        future.result(5)
        assert not pins
        base = LearningScheduler()
        base.runtime = SimpleNamespace(agent=supervisor._base_agent)
        ran_base = Event()
        base._run_completed_task_learning_repair = lambda *, deadline: ran_base.set()
        supervisor._submit_learning_repair(base, deadline=time.monotonic() + 1)
        assert supervisor._learning_repair_future is not future
        assert ran_base.wait(3)
        supervisor._learning_repair_future.result(5)
        monkeypatch.setattr(store, "pending_learning_page", page)
        for _ in range(8):
            scheduler._repair_completed_task_learning_wakes(deadline=time.monotonic() + 1)
            if supervisor._learning_repair_future is not None:
                supervisor._learning_repair_future.result(5)
            if store.require(completion.task_id).metadata.get("task_learning_wake_id"):
                break
    assert not pins and store.require(completion.task_id).metadata["task_learning_wake_id"] == old_wake
    assert [item.wake_signal_id for item in host.conversation_store.wakes.pending()] == [old_wake]


def test_gateway_learning_repair_rotates_all_owners_in_stable_planner_order(monkeypatch):
    import time
    from concurrent.futures import Future

    from agent_py_agent.agent.conversation import runtime
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
    from agent_py_agent.cli.gateway_loops import _BackgroundMainSupervisor

    submitted, futures = [], []

    def submit(job):
        _runner, scheduler, _budget = job.args
        submitted.append(scheduler)
        future = Future()
        futures.append(future)
        return future

    monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", lambda: SimpleNamespace(submit=submit))
    supervisor = _BackgroundMainSupervisor.__new__(_BackgroundMainSupervisor)
    supervisor._shutdown_control = BackgroundShutdown()
    supervisor._learning_repair_future = None
    supervisor._learning_repair_scheduler = None
    supervisor._learning_repair_pending = OrderedDict()
    first, second, third = object(), object(), object()

    def offer(scheduler):
        supervisor._submit_learning_repair(scheduler, deadline=time.monotonic() + 1)

    offer(first)
    futures[-1].set_result(None)
    offer(second)
    offer(third)
    offer(third)
    futures[-1].set_result(None)
    offer(first)
    assert submitted == [first, second, third]
    assert list(supervisor._learning_repair_pending.values()) == [first]
    offer(second)
    offer(third)
    futures[-1].set_result(None)
    offer(first)
    assert submitted == [first, second, third, first]
    assert list(supervisor._learning_repair_pending.values()) == [second]


@pytest.mark.parametrize("scoped_history", [False, True])
def test_gateway_history_backfill_does_not_hold_another_owner_dispatch(tmp_path, monkeypatch, scoped_history):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from threading import Event

    from agent_py_agent.agent.conversation import runtime
    from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.scheduler import history_index
    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
    from agent_py_agent.cli import gateway_loops

    class OwnerScheduler(SimpleNamespace):
        pass

    def setup_owner(root, *, scoped):
        if scoped:
            return _setup(root)
        store = ConversationStore(root / "conversations")
        thread = store.threads.get_or_create({
            "canonical_user_id": "local/main",
            "channel": "cli",
            "channel_conversation_id": "local-main-chat",
            "channel_user_id": "local/main",
            "now": 900.0,
        })
        repo = SchedulerRepository(
            root / "scheduler", owner_provider="local", owner_kind="main", owner_id="local/main",
        )
        return store, thread, repo

    history_store, history_thread, repository = setup_owner(tmp_path / "history", scoped=scoped_history)
    _create(repository, history_thread.thread_id, name="existing history")
    historical, = repository.reserve_due_runs(now=1000)
    claim = repository.claim_run(historical["run_id"], lease_seconds=30, now=1001)
    repository.finish_run(claim["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=1002))
    index = repository._history_index
    index.path.unlink()
    index._install()
    assert not index.checkpoint().complete
    due = _create(repository, history_thread.thread_id, name="dispatch after history catch-up")
    unrelated_store, thread, unrelated_repo = setup_owner(tmp_path / "other", scoped=not scoped_history)
    _create(unrelated_repo, thread.thread_id, name="independent dispatch")
    prepare = SchedulerService(unrelated_repo, conversation_store=unrelated_store)
    with_history = OwnerScheduler(runtime=SimpleNamespace(agent=object()),
                                  scheduler_service=SchedulerService(repository, conversation_store=history_store))
    unrelated = OwnerScheduler(runtime=SimpleNamespace(agent=object()), scheduler_service=prepare)
    supervisor = gateway_loops._BackgroundMainSupervisor.__new__(gateway_loops._BackgroundMainSupervisor)
    supervisor._channels = None
    supervisor._base_scheduler = unrelated if scoped_history else with_history
    supervisor._base_agent = supervisor._base_scheduler.runtime.agent
    scoped = with_history if scoped_history else unrelated
    supervisor._owner_schedulers = {id(scoped.runtime.agent): scoped}
    supervisor._owner_pool = SimpleNamespace(hard_agents=lambda: [scoped.runtime.agent],
                                             pin=lambda agent, **kwargs: nullcontext(agent))
    supervisor._shutdown_control = BackgroundShutdown()
    supervisor._scheduler_history_work = None
    supervisor._scheduler_history_pending = OrderedDict()
    supervisor._scheduler_history_results = {}
    schedulers = {item.runtime.agent: item for item in (with_history, unrelated)}
    monkeypatch.setattr(gateway_loops, "_build_background_scheduler", lambda agent, _channels: schedulers[agent])
    for agent in schedulers:
        assert supervisor._new_owner_scheduler(agent) is schedulers[agent]
    entered, release = Event(), Event()
    put_record = index._put_record

    def stalled_backfill_row(conn, state, raw, position, length, line=None):
        # 只有回填会携带规范历史原行；在其写事务内暂停，不拦同源的派发读和新追加。
        if line is not None and raw.get("run_id") == historical["run_id"] and not entered.is_set():
            assert conn.in_transaction
            entered.set()
            assert release.wait(5)
        return put_record(conn, state, raw, position, length, line)

    monkeypatch.setattr(index, "_put_record", stalled_backfill_row)
    # 派发也会读同一来源的首尾锚点；即使它先到，也不能被当成回填卡住。
    assert history_index.history_source_anchor(index.source) is not None
    assert not entered.is_set()
    with ThreadPoolExecutor(1) as worker:
        monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", lambda: worker)
        discovery_entered, discovery_release = Event(), Event()

        def stalled_discovery():
            discovery_entered.set()
            assert discovery_release.wait(10)

        discovery = worker.submit(stalled_discovery)
        try:
            assert discovery_entered.wait(3)
            with_history.scheduler_service.prepare_tick_slice(
                now=1000, deadline=time.monotonic() + 1, limit=16, notify=lambda: None,
            )
            first = supervisor._scheduler_history_work[1]
            assert entered.wait(3)
            for _ in range(16):
                prepare.prepare_tick_slice(now=1000, deadline=time.monotonic() + 1, limit=16, notify=lambda: None)
                pending = unrelated_store.wakes.pending()
                if pending and unrelated_repo.get_active_run(pending[0].root_task_id)["wake_signal_id"]:
                    break
            wake, = unrelated_store.wakes.pending()
            assert unrelated_repo.get_active_run(wake.root_task_id)["wake_signal_id"] == wake.wake_signal_id
            assert supervisor._scheduler_history_work[1] is first and not first.done()
            assert not discovery.done()
            release.set()
            assert first.result(5)["complete"]
            assert supervisor._advance_scheduler_history_repair(with_history, time.monotonic() + 1)["complete"]
            for _ in range(16):
                with_history.scheduler_service.prepare_tick_slice(
                    now=1000, deadline=time.monotonic() + 1, limit=16, notify=lambda: None,
                )
                history_pending = history_store.wakes.pending()
                if history_pending and repository.get_active_run(history_pending[0].root_task_id)["wake_signal_id"]:
                    break
            history_wake, = history_store.wakes.pending()
            run = repository.get_active_run(history_wake.root_task_id)
            assert run["job_id"] == due["job_id"] and run["wake_signal_id"] == history_wake.wake_signal_id
            assert not discovery.done()
        finally:
            release.set()
            discovery_release.set()
            executor = getattr(supervisor, "_scheduler_history_executor", None)
            if executor is not None:
                executor.shutdown(wait=True)
    rows, errors = repository.history()
    assert not errors and [row["run_id"] for row in rows] == [historical["run_id"]]


@pytest.mark.parametrize("lagged_is_local", [False, True])
def test_scheduler_history_repair_round_robin_skips_caught_up_owners(monkeypatch, lagged_is_local):
    import time
    from concurrent.futures import Future

    from agent_py_agent.cli import gateway_loops

    class RepairSlot:
        def __init__(self):
            self.future = None
            self.selected = []

        def submit(self, _operation, scheduler, _budget):
            assert self.future is None or self.future.done()
            self.selected.append(scheduler)
            self.future = Future()
            return self.future

    owners = [
        SimpleNamespace(
            runtime=SimpleNamespace(agent=object()),
            scheduler_service=SimpleNamespace(_tick_progress=SimpleNamespace(history_pending=False)),
            watermark=(index,),
        )
        for index in range(53)
    ]
    supervisor = gateway_loops._BackgroundMainSupervisor.__new__(gateway_loops._BackgroundMainSupervisor)
    supervisor._base_scheduler = owners[0]
    supervisor._owner_schedulers = {id(owner.runtime.agent): owner for owner in owners[1:]}
    supervisor._shutdown_control = SimpleNamespace(stopping=False)
    supervisor._scheduler_history_work = None
    supervisor._scheduler_history_pending = OrderedDict()
    supervisor._scheduler_history_results = {}
    slot = supervisor._scheduler_history_executor = RepairSlot()
    monkeypatch.setattr(supervisor, "_scheduler_history_watermark", lambda owner: owner.watermark)

    def tick(owner):
        result = supervisor._advance_scheduler_history_repair(owner, time.monotonic() + 1)
        owner.scheduler_service._tick_progress.history_pending = not result["complete"]
        return result

    for owner in owners:
        tick(owner)
    for owner in owners:
        assert slot.selected[-1] is owner
        slot.future.set_result({"complete": True})
        assert tick(owner)["complete"]
    assert slot.selected == owners
    assert supervisor._scheduler_history_work is None

    lagged = owners[0 if lagged_is_local else -1]
    lagged.watermark += (1,)
    assert not tick(lagged)["complete"]
    for _ in range(4):
        slot.future.set_result({"complete": False})
        for owner in owners:
            assert tick(owner)["complete"] == (owner is not lagged)
        assert slot.selected[-1] is lagged
    assert slot.selected[len(owners):] == [lagged] * 5

    # 回执在新写入前启动，不能结清新水位；投影完整后还要续跑旧索引清理。
    lagged.watermark += (2,)
    slot.future.set_result({"complete": True})
    assert not tick(lagged)["complete"]
    slot.future.set_result({"complete": True, "cleanup_pending": True})
    assert tick(lagged)["complete"]
    assert slot.selected[-1] is lagged
    slot.future.set_result({"complete": True})
    assert tick(lagged)["complete"]
    assert supervisor._scheduler_history_work is None

    # 后续阶段可在规范源水位不变时发现派生索引欠账。
    lagged.scheduler_service._tick_progress.history_pending = True
    assert not tick(lagged)["complete"]
    assert slot.selected[-1] is lagged


def _observe_dispatch_clock(guard, clock):
    # 队列元数据逐代发布辅助时钟，但不等待 SQLite 写者、不读回或合并其它运行的续租。
    write_scope = clock.write_scope

    def nonblocking(*, timeout):
        assert timeout == 0
        return write_scope(timeout=timeout)

    def no_renewals(*_args, **_kwargs):
        pytest.fail("queued dispatch read claim renewals")

    guard.setattr(clock, "write_scope", nonblocking)
    guard.setattr(clock, "apply_renewals", no_renewals)
    guard.setattr(clock, "apply_selected_renewals", no_renewals)


# 一拍只有 75 毫秒，慢盘上发出唤醒后就到点，唤醒编号按约定留给下一拍挂接；这里只看一拍做完的结果，所以时间停着。
def test_queued_dispatch_keeps_claim_clock_and_preserves_renewal(tmp_path, monkeypatch, product_clock):
    import time

    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

    store, thread, repository = _setup(tmp_path)
    due = repository.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    _create(repository, thread.thread_id, name="active with a renewed claim")
    first, = repository.reserve_due_runs(now=1000)
    claim = repository.claim_run(first["run_id"], lease_seconds=30, now=1001)
    _create(repository, thread.thread_id, name="ready for dispatch")
    second, = repository.reserve_due_runs(now=1002)
    assert repository.heartbeat_run(first["run_id"], claim["claim_id"], lease_seconds=90, now=1003)
    before = due.owner_due_projection(repository.due_owner, deadline=time.monotonic() + 1)
    clock = repository._claim_clock

    service = SchedulerService(repository, conversation_store=store)
    service._tick_progress.phase = 7  # dispatch
    with monkeypatch.context() as guard:
        _observe_dispatch_clock(guard, clock)
        service.prepare_tick_slice(now=1004, deadline=time.monotonic() + 1, limit=16, notify=lambda: None)
    from agent_py_agent.agent.scheduler.repository import _CLAIM_CLOCK_PROJECTION_PREFIX

    with clock._connection() as connection:
        assert clock.current_source(connection) == _CLAIM_CLOCK_PROJECTION_PREFIX + repository._claim_store_generation()
    signal, = store.wakes.pending()
    assert signal.root_task_id == second["run_id"]
    assert repository.get_active_run(second["run_id"])["wake_signal_id"] == signal.wake_signal_id
    assert due.owner_due_projection(repository.due_owner, deadline=time.monotonic() + 1) == before
    assert repository.get_active_run(first["run_id"])["claim_expires_at"] == 1093
    assert repository.heartbeat_run(first["run_id"], claim["claim_id"], lease_seconds=90, now=1005)
    assert repository.get_active_run(first["run_id"])["claim_expires_at"] == 1095


def test_busy_optional_claim_clock_releases_leaf_after_due_reservation(tmp_path, caplog):
    import logging
    import sqlite3
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
    from agent_py_agent.agent.scheduler.repository import (
        _CLAIM_CLOCK_PROJECTION_PREFIX,
        scheduler_tick_deadline,
    )

    _, thread, repository = _setup(tmp_path)
    repository.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    _create(repository, thread.thread_id, name="active while clock is busy")
    first, = repository.reserve_due_runs(now=1000)
    claim = repository.claim_run(first["run_id"], lease_seconds=30, now=1001)
    _create(repository, thread.thread_id, name="due despite a busy auxiliary clock")
    assert repository.heartbeat_run(first["run_id"], claim["claim_id"], lease_seconds=90, now=1002)

    def reserve():
        deadline = time.monotonic() + 2
        with scheduler_tick_deadline(deadline):
            return repository.reserve_due_runs(now=1003, page=SchedulerTickPage(deadline, limit=16))

    with ThreadPoolExecutor(1) as pool, closing(sqlite3.connect(repository._claim_clock.path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            with caplog.at_level(logging.DEBUG, logger="agent_py_agent.agent.scheduler.repository"):
                reserved, = pool.submit(reserve).result(timeout=2)
            with locked_json_path(repository.store_path, blocking=False):
                assert reserved["status"] == "queued"
            deferred, = [
                record for record in caplog.records if "SCHEDULER_CLAIM_CLOCK_SYNC_DEFERRED" in record.message
            ]
            assert deferred.levelno == logging.DEBUG and not deferred.exc_info
            assert "reason=lock_contended" in deferred.message
            assert "effect_outcome=store_committed" in deferred.message
        finally:
            writer.rollback()

    assert repository.get_active_run(reserved["run_id"])["status"] == "queued"
    assert repository.get_active_run(first["run_id"])["claim_expires_at"] == 1092
    assert repository.heartbeat_run(first["run_id"], claim["claim_id"], lease_seconds=90, now=1005)
    assert repository.get_active_run(first["run_id"])["claim_expires_at"] == 1095
    clock = repository._claim_clock
    with closing(clock.connect()) as conn:
        assert clock.current_source(conn) == f"{_CLAIM_CLOCK_PROJECTION_PREFIX}{repository._claim_store_generation()}"


def test_auxiliary_clock_logged_by_lock_errno_or_io_failure(tmp_path, monkeypatch, caplog):
    import errno
    import logging

    _, thread, repository = _setup(tmp_path)
    _create(repository, thread.thread_id, name="classify optional clock write errors")
    errors = iter((BlockingIOError(errno.EBUSY, "clock locked"), OSError(errno.EIO, "clock I/O failed")))

    def fail_optional_sync(*_args, **_kwargs):
        raise next(errors)

    monkeypatch.setattr(repository, "_refresh_claim_clock", fail_optional_sync)
    with caplog.at_level(logging.DEBUG, logger="agent_py_agent.agent.scheduler.repository"):
        run, = repository.reserve_due_runs(now=1000)
        claim = repository.claim_run(run["run_id"], lease_seconds=30, now=1001)
    assert claim["status"] == "claimed"
    busy, failed = [row for row in caplog.records if "SCHEDULER_CLAIM_CLOCK_SYNC_DEFERRED" in row.message]
    assert busy.levelno == logging.DEBUG and not busy.exc_info
    assert "reason=lock_contended" in busy.message and f"errno={errno.EBUSY}" in busy.message
    assert failed.levelno == logging.WARNING and failed.exc_info[0] is OSError
    assert "reason=sync_failed" in failed.message and f"errno={errno.EIO}" in failed.message


def test_legacy_due_repair_waits_for_explicit_completion_and_backs_off(tmp_path, monkeypatch):
    from agent_py_agent.cli import gateway_loops

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(gateway_loops, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(gateway_loops, '_startup_grace_active', lambda _controller: False)
    reports = iter([{'errors': 1, 'completed': False}, {'scanned': 1}, {'completed': True}])
    attempts = []

    def repair(owners_dir):
        assert owners_dir == tmp_path
        attempts.append(clock.now)
        if len(attempts) == 1:
            raise OSError('owner directory temporarily inaccessible')
        return next(reports)

    controller = gateway_loops._GatewaySchedulerDueController.__new__(gateway_loops._GatewaySchedulerDueController)
    controller._base_agent = SimpleNamespace(home_paths=SimpleNamespace(owners_dir=tmp_path))
    controller._due_index = SimpleNamespace(repair_legacy_owner_ledgers=repair)
    controller._legacy_repair_done = False
    controller._legacy_repair_retry_at = 0.0
    backoff = gateway_loops.BACKGROUND_MAIN_ERROR_BACKOFF_SECONDS

    for expected_attempts in (1, 2, 3):
        controller._repair_legacy_once()
        assert len(attempts) == expected_attempts
        assert controller._legacy_repair_done is False
        clock.now += backoff / 2
        controller._repair_legacy_once()
        assert len(attempts) == expected_attempts
        clock.now += backoff / 2

    controller._repair_legacy_once()
    assert controller._legacy_repair_done is True
    clock.now += backoff
    controller._repair_legacy_once()
    assert attempts == [100.0 + i * backoff for i in range(4)]
