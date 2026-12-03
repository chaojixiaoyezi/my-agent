"""原 Gateway 调度准备链的截止时间、键续点和持久状态回归。"""
from types import SimpleNamespace

from agent_py_agent.agent.conversation import process_events, runtime
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.tests.test_scheduler_service import _create, _setup


class _PrepareTick(runtime._BackgroundSchedulerThreadLaneMixin, runtime._BackgroundSchedulerTickMixin):
    def __init__(self, service):
        self.scheduler_service = service
        self.runtime = SimpleNamespace(agent=None)

    def _process_collaboration_cases(self, **_kwargs):
        pass

    def _reclaim_orphaned_attempts(self, **_kwargs):
        pass

    def _enqueue_unfinished_task_resume_wakes(self, **_kwargs):
        pass

    def _repair_completed_task_learning_wakes(self):
        pass


def _waiting_run(repo, thread, *, name):
    job = _create(repo, thread.thread_id, name=name)
    run = repo.reserve_manual_run(job["job_id"], now=900)
    claim = repo.claim_run(run["run_id"], lease_seconds=30, now=905)
    assert claim is not None
    repo.park_run_waiting(claim["run_id"], claim["claim_id"], now=906)
    return run["run_id"]


def test_gateway_prepare_waiting_yields_before_next_phase_and_resumes_key(tmp_path, monkeypatch):
    store, thread, repo = _setup(tmp_path)
    first, second = sorted((_waiting_run(repo, thread, name="wait1"), _waiting_run(repo, thread, name="wait2")))
    service = SchedulerService(repo, conversation_store=store)
    scheduler = _PrepareTick(service)
    clock = [runtime.time.monotonic()]
    visited, reserved = [], []
    reserve_due = repo.reserve_due_runs
    reconcile = service.reconcile_waiting_run

    def slow_waiting(run_id, **kwargs):
        visited.append(run_id)
        result = reconcile(run_id, **kwargs)
        clock[0] += 0.030
        return result

    def record_due(**kwargs):
        reserved.append(clock[0])
        return reserve_due(**kwargs)

    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda _agent: None)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(service, "reconcile_waiting_run", slow_waiting)
    monkeypatch.setattr(repo, "reserve_due_runs", record_due)

    scheduler.prepare_tick(now=950, include_orphan_supervision=False, deadline=clock[0] + 0.5)
    assert visited == [first]
    assert not reserved
    assert repo.get_active_run(first)["status"] == "waiting"

    for tick in range(8):
        scheduler.prepare_tick(now=951 + tick, include_orphan_supervision=False, deadline=clock[0] + 0.025)
        if len(visited) > 1:
            break
    assert visited == [first, second]
    assert reserved
    assert repo.get_active_run(second)["status"] == "waiting"


def test_cold_gateway_prepare_resumes_durable_history_without_canonical_scan(tmp_path, monkeypatch):
    import json
    from contextlib import closing

    from agent_py_agent.agent.scheduler import repository as scheduler_repository
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository, SchedulerRunFinish

    store, thread, repo = _setup(tmp_path)
    run_id = _waiting_run(repo, thread, name="cold")
    terminal = scheduler_repository._terminal_run_payload(
        repo.get_active_run(run_id),
        SchedulerRunFinish(status="done", response="persisted completion", delivery_status="sent", now=920),
        now=920,
    )
    with repo.history_path.open("w") as sink:
        for i in range(12_000):
            sink.write(json.dumps({**terminal, "run_id": f"srun_history_{i:05d}"}) + "\n")
        sink.write(json.dumps(terminal) + "\n")
    source = repo.history_path.stat()
    original_put = type(repo._history_index)._put_record
    clock = [runtime.time.monotonic()]
    visited = []

    def reject_full_scan(*_args, **_kwargs):
        raise AssertionError("Gateway cold history must use the existing SQLite cursor")

    def slow_record(index, conn, state, raw, position, length, line=None):
        visited.append(raw["run_id"])
        result = original_put(index, conn, state, raw, position, length, line)
        clock[0] += 0.010
        return result

    def cold_repository():
        return SchedulerRepository(
            repo.root, owner_provider="feishu", owner_kind="user", owner_id="user-1",
        )

    monkeypatch.setattr(scheduler_repository, "_history_membership_fallback", reject_full_scan)
    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda _agent: None)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    cold = cold_repository()
    scheduler = _PrepareTick(SchedulerService(cold, conversation_store=store))
    with monkeypatch.context() as slow:
        slow.setattr(type(cold._history_index), "_put_record", slow_record)
        scheduler.prepare_tick(now=950, include_orphan_supervision=False, deadline=clock[0] + 0.025)
        with closing(cold._history_index._connect(read_only=True)) as conn:
            first_pos = cold._history_index._state(conn)["cursor"]
        assert 0 < first_pos < source.st_size
        assert visited == [f"srun_history_{i:05d}" for i in range(3)]
        assert cold.get_active_run(run_id)["status"] == "waiting"

        reopened = cold_repository()
        scheduler = _PrepareTick(SchedulerService(reopened, conversation_store=store))
        scheduler.prepare_tick(now=951, include_orphan_supervision=False, deadline=clock[0] + 0.025)
        with closing(reopened._history_index._connect(read_only=True)) as conn:
            assert reopened._history_index._state(conn)["cursor"] > first_pos
        assert visited == [f"srun_history_{i:05d}" for i in range(6)]

    for tick in range(16):
        scheduler.prepare_tick(now=952 + tick, include_orphan_supervision=False, deadline=clock[0] + 0.025)
        if reopened.get_active_run(run_id) is None:
            break
    assert reopened.get_active_run(run_id) is None
    assert reopened.effect_run(run_id)["delivery_status"] == "sent"
    assert reopened.effect_run(run_id)["response"] == "persisted completion"
    assert repo.history_path.stat().st_size == source.st_size
    assert not store.wakes.pending()


def test_history_sqlite_writer_contention_yields_before_release(tmp_path):
    import sqlite3
    from contextlib import closing
    from threading import Event, Thread

    _store, _thread, repo = _setup(tmp_path)
    repo.history_path.write_text('{"run_id":"srun_old"}\n')
    finished = Event()
    outcomes = []

    def run():
        try:
            outcomes.append(repo._advance_history_index_slice(deadline=runtime.time.monotonic() + 0.025))
        finally:
            finished.set()

    with closing(sqlite3.connect(repo._history_index.path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        worker = Thread(target=run, daemon=True)
        worker.start()
        try:
            assert finished.wait(2), "history slice waited for the external SQLite writer"
            assert not outcomes[0]["complete"] and outcomes[0]["rows"] == 0
        finally:
            writer.rollback()
            worker.join(3)
    outcome = repo._advance_history_index_slice(deadline=runtime.time.monotonic() + 0.5)
    assert outcome["complete"] and outcome["cursor"] == repo.history_path.stat().st_size


def test_event_reservation_keeps_second_batch_and_resumes_dispatch_after_deadline(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler import event_source_repository
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.tests.test_scheduler_event_sources import event, repository, schedule

    store, thread, _ = _setup(tmp_path / "conversation")
    repo = repository(tmp_path)
    first, second = sorted(repo.create_job(SchedulerJobCreateRequest(
        name=name, prompt="prepare event", thread_id=thread.thread_id, schedule=schedule(),
        creator={"channel": "feishu", "actor_id": "human-1"}, source_request_id=name, now=900,
    ))[0]["job_id"] for name in ("event1", "event2"))
    assert repo.accept_source_event(event(), now=905)["subscriptions"] == 2
    scheduler = _PrepareTick(SchedulerService(repo, conversation_store=store))
    clock = [runtime.time.monotonic()]
    event_model_prompt = event_source_repository.event_model_prompt

    def slow_once(*args, **kwargs):
        clock[0] += 0.030
        return event_model_prompt(*args, **kwargs)

    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda _agent: None)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    with monkeypatch.context() as slow:
        slow.setattr(event_source_repository, "event_model_prompt", slow_once)
        scheduler.prepare_tick(now=950, include_orphan_supervision=False, deadline=clock[0] + 0.025)
    runs = repo.queued_runs(now=950)
    assert len(runs) == 1 and runs[0]["job_id"] == first
    assert runs[0]["event_batch"][0]["ingress_id"] == "ingress-message-1"
    assert repo.get_job(second)["event_source_state"][""]["pending"]
    assert not store.wakes.pending()

    for tick in range(8):
        scheduler.prepare_tick(now=951 + tick, include_orphan_supervision=False, deadline=clock[0] + 0.025)
        if len(store.wakes.pending()) == 2:
            break
    queued = repo.queued_runs(now=960)
    assert {run["job_id"] for run in queued} == {first, second}
    assert all(run["event_batch"][0]["ingress_id"] == "ingress-message-1" for run in queued)
    assert len(store.wakes.pending()) == 2
    assert not repo.get_job(second)["event_source_state"][""]["pending"]


def test_paged_death_recovery_never_requeues_started_run_or_repeats_terminal(tmp_path, monkeypatch):
    import json

    from agent_py_agent.agent.scheduler import repository as scheduler_repository

    store, thread, repo = _setup(tmp_path)
    service = SchedulerService(repo, conversation_store=store)
    scheduler = _PrepareTick(service)
    run_ids = []
    for name in ("recover1", "recover2"):
        job = _create(repo, thread.thread_id, name=name)
        run_id = repo.reserve_manual_run(job["job_id"], now=900)["run_id"]
        claim = repo.claim_run(run_id, lease_seconds=30, now=905)
        repo.mark_run_running(run_id, claim["claim_id"], now=906)
        run_ids.append(run_id)
    first, second = sorted(run_ids)
    raw = json.loads(repo.store_path.read_text())
    for run_id, pid in ((first, 51), (second, 52)):
        raw["runs"][run_id]["runner_pid"] = pid
    repo.store_path.write_text(json.dumps(raw))
    clock = [runtime.time.monotonic()]
    probed = []

    def slow_dead(pid):
        probed.append(pid)
        clock[0] += 0.030
        return "dead"

    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda _agent: None)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    with monkeypatch.context() as slow:
        slow.setattr(scheduler_repository, "_process_state", slow_dead)
        scheduler.prepare_tick(now=950, include_orphan_supervision=False, deadline=clock[0] + 0.025)
    assert probed == [51]
    assert repo.get_active_run(first)["status"] == "running"
    assert repo.get_active_run(second)["status"] == "running"

    monkeypatch.setattr(scheduler_repository, "_process_state", lambda pid: probed.append(pid) or "dead")
    for tick in range(8):
        scheduler.prepare_tick(now=951 + tick, include_orphan_supervision=False, deadline=clock[0] + 0.025)
    assert probed == [51, 51, 52]
    assert not repo.get_active_run(first) and not repo.get_active_run(second)
    assert not store.wakes.pending()
    rows, errors = repo.history()
    assert not errors
    assert {row["run_id"]: row["status"] for row in rows} == {first: "unknown", second: "unknown"}
    assert len(repo.history_path.read_text().splitlines()) == 2


def test_dispatch_sweep_resumes_large_canonical_backlog_during_inserts(tmp_path, monkeypatch):
    import json

    from agent_py_agent.agent.common.json_io import write_text_file_atomic_unlocked
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.repository import _reserved_run
    from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES

    _store, thread, repo = _setup(tmp_path)
    template = _create(repo, thread.thread_id, name="dispatch backlog")
    new_job_ids = [f"job_new_{index}" for index in range(3)]
    with repo._mutation_scope() as (state, _admission):
        jobs, runs = state["jobs"], state["runs"]
        for index in range(1500):
            job_id = f"job_{index:032x}"
            job = {**template, "job_id": job_id, "name": f"dispatch backlog {index}",
                   "source_request_id": job_id}
            run = _reserved_run(job, trigger="manual", scheduled_for=900 - index % 13,
                                dispatch_after=902, now=900)
            jobs[job_id], runs[run["run_id"]] = job, run
        for job_id in new_job_ids:
            jobs[job_id] = {**template, "job_id": job_id, "source_request_id": job_id}
        # 兼容的紧凑格式，真实解析与原写事务均消费同一份规范 JSON。
        write_text_file_atomic_unlocked(repo.store_path, json.dumps(state, sort_keys=True))
    expected = sorted((row["scheduled_for"], row["run_id"]) for row in runs.values())
    assert repo.store_path.stat().st_size > 3_500_000

    clock = [runtime.time.monotonic()]
    snapshot = repo._store_snapshot
    parse_run = repo._parse_run
    page_reads = []
    page_parses = []
    reading_page = False

    def record_snapshot(**kwargs):
        result = snapshot(**kwargs)
        if reading_page:
            page_reads.append(result["updated_at"])
            if len(page_reads) == 1:
                clock[0] += 0.030
        return result

    def slow_parse(raw, **kwargs):
        result = parse_run(raw, **kwargs)
        if reading_page:
            clock[0] += 0.006
            page_parses.append(result[0]["run_id"])
        return result

    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(repo, "_store_snapshot", record_snapshot)
    monkeypatch.setattr(repo, "_parse_run", slow_parse)

    def read_page(after):
        nonlocal reading_page
        page = SchedulerTickPage(clock[0] + 0.025, limit=16, after=after)
        reading_page = True
        try:
            batch = list(repo.dispatchable_run_page(page, now=930))
        finally:
            reading_page = False
        return batch, page.after

    batch, after = read_page(None)
    assert batch == [] and after is not None
    inserted = []
    observed = []
    for iteration in range(len(expected)):
        if iteration < len(new_job_ids):
            run = repo.reserve_manual_run(new_job_ids[iteration], now=870 + iteration)
            inserted.append(run["run_id"])
        parsed = len(page_parses)
        batch, after = read_page(after)
        assert len(batch) <= 16
        assert len(page_parses) - parsed <= 5
        observed.extend((row["scheduled_for"], row["run_id"]) for row in batch)
        if after is None:
            break
    assert observed == expected
    assert len(page_reads) == 1
    assert len(page_parses) == len(expected)

    for _ in range(1 + len(expected) // STORAGE_LANE_SLICE_ENTRIES):
        batch, after = read_page(after)
        if batch:
            break
    assert [row["run_id"] for row in batch[:3]] == inserted
    assert len(page_reads) == 2


def test_paged_dispatch_cas_refuses_late_waiting_run_and_stale_preflight_failure(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, _dispatch_queued_runs

    store, thread, repo = _setup(tmp_path)
    service = SchedulerService(repo, conversation_store=store)
    for error in ("", "SCHEDULER_SKILL_NOT_AVAILABLE"):
        job = _create(repo, thread.thread_id, name=f"claim during preparation {error}")
        queued = repo.reserve_manual_run(job["job_id"], now=900)

        def park_during_preflight(run):
            assert run["run_id"] == queued["run_id"]
            claim = repo.claim_run(run["run_id"], lease_seconds=30, now=905)
            repo.park_run_waiting(claim["run_id"], claim["claim_id"], now=906)
            return error

        monkeypatch.setattr(service, "_skill_reference_error", park_during_preflight)
        page = SchedulerTickPage(runtime.time.monotonic() + 1.0, 16)
        assert not _dispatch_queued_runs(service, now=950, limit=16, page=page)
        live = repo.get_active_run(queued["run_id"])
        assert live["status"] == "waiting" and live["claim_epoch"] == 1
        assert not live["wake_signal_id"]
    assert not store.wakes.pending()
    assert not repo.history()[0]


def test_dispatch_resumes_original_admission_context_and_wake_attachment(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, _dispatch_queued_runs
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRunFinish,
        scheduler_tick_deadline,
    )

    store, thread, repo = _setup(tmp_path)
    service = SchedulerService(repo, conversation_store=store)
    completed = _create(repo, thread.thread_id, name="older completed run")
    old_run = repo.reserve_manual_run(completed["job_id"], now=900)
    claim = repo.claim_run(old_run["run_id"], lease_seconds=30, now=905)
    repo.finish_run(old_run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=906))
    job = _create(repo, thread.thread_id, name="slow durable dispatch")
    run_id = repo.reserve_manual_run(job["job_id"], now=900)["run_id"]
    clock = [runtime.time.monotonic()]
    load = repo._load_store_unlocked

    def slow_load(**kwargs):
        result = load(**kwargs)
        clock[0] += 0.030
        return result

    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(repo, "_load_store_unlocked", slow_load)

    after = None

    def dispatch_slice():
        nonlocal after
        page = SchedulerTickPage(clock[0] + 0.025, limit=16, after=after)
        with scheduler_tick_deadline(page.deadline):
            result = _dispatch_queued_runs(service, now=950, limit=16, page=page)
        after = page.after
        return result

    assert dispatch_slice() == []
    assert repo.get_active_run(run_id)["dispatch_admitted"]
    assert not store.wakes.pending()
    assert dispatch_slice() == []
    pending, = store.wakes.pending()
    assert pending.root_task_id == run_id
    assert repo.get_active_run(run_id)["execution_context"]
    assert not repo.get_active_run(run_id)["wake_signal_id"]
    assert dispatch_slice() == [pending.wake_signal_id]
    assert repo.get_active_run(run_id)["wake_signal_id"] == pending.wake_signal_id
    assert store.wakes.pending() == [pending]
    assert after is None
