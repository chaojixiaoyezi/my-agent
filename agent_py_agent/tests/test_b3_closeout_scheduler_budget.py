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

    def _repair_completed_task_learning_wakes(self, **_kwargs):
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

    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda _agent, **_kwargs: None)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(service, "reconcile_waiting_run", slow_waiting)
    monkeypatch.setattr(repo, "reserve_due_runs", record_due)

    scheduler.prepare_tick(now=950, include_orphan_supervision=False, deadline=clock[0] + 0.025)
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
    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda _agent, **_kwargs: None)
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

    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda _agent, **_kwargs: None)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    with monkeypatch.context() as slow:
        slow.setattr(event_source_repository, "event_model_prompt", slow_once)
        scheduler.prepare_tick(now=950, include_orphan_supervision=False, deadline=clock[0] + 0.025)
    runs = repo.queued_runs(now=950)
    assert not runs and not store.wakes.pending()
    assert scheduler.scheduler_service.tick_slice_pending()
    assert all(repo.get_job(job_id)["event_source_state"][""]["pending"] for job_id in (first, second))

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

    monkeypatch.setattr(process_events, "reconcile_process_completions", lambda _agent, **_kwargs: None)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    with monkeypatch.context() as slow:
        slow.setattr(scheduler_repository, "_process_state", slow_dead)
        scheduler.prepare_tick(now=950, include_orphan_supervision=False, deadline=clock[0] + 0.025)
    assert probed == [51]
    assert repo.get_active_run(first)["status"] == "running"
    assert repo.get_active_run(second)["status"] == "running"

    monkeypatch.setattr(scheduler_repository, "_process_state", slow_dead)
    for tick in range(12):
        scheduler.prepare_tick(now=951 + tick, include_orphan_supervision=False, deadline=clock[0] + 0.025)
    assert probed == [51, 52]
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
            return [], error

        monkeypatch.setattr(service, "resolve_skill_references", park_during_preflight)
        page = SchedulerTickPage(runtime.time.monotonic() + 1.0, 16)
        assert not _dispatch_queued_runs(service, now=950, limit=16, page=page)
        live = repo.get_active_run(queued["run_id"])
        assert live["status"] == "waiting" and live["claim_epoch"] == 1
        assert not live["wake_signal_id"]
    assert not store.wakes.pending()
    assert not repo.history()[0]


def test_dispatch_resumes_original_admission_context_and_wake_attachment(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler import repository as scheduler_repository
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
    write = scheduler_repository.write_text_file_atomic_unlocked

    def slow_write(path, content):
        write(path, content)
        if path == repo.store_path:
            clock[0] += 0.030

    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler_repository, "write_text_file_atomic_unlocked", slow_write)

    after = None

    def dispatch_slice():
        nonlocal after
        page = SchedulerTickPage(clock[0] + 0.025, limit=16, after=after)
        with scheduler_tick_deadline(page.deadline):
            result = _dispatch_queued_runs(service, now=950, limit=16, page=page)
        after = page.after
        return result

    assert dispatch_slice() == []
    assert repo.get_active_run(run_id)["dispatch_reserved"]
    assert not repo.get_active_run(run_id).get("dispatch_admitted")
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


def _due_backlog(root):
    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository

    conversations, thread, _repo = _setup(root / "conversation")
    options = {
        "owner_provider": "feishu", "owner_kind": "user", "owner_id": "user-1",
        "due_index": SchedulerDueIndex(root / "due.sqlite3"),
    }
    repository = SchedulerRepository(root / "owner" / "data" / "scheduler", **options)
    template = _create(repository, thread.thread_id, name="overdue periodic job")
    with repository._mutation_scope() as (state, admission):
        state["jobs"].clear()
        for index in range(4000):
            job_id = f"job_{index:032x}"
            state["jobs"][job_id] = {**template, "job_id": job_id, "source_request_id": job_id}
        repository._write_store_unlocked(state, admission)
    return conversations, repository, options


def test_due_backlog_reserves_and_attaches_real_wakes_on_cold_and_warm_slices(tmp_path, monkeypatch):
    import json

    from agent_py_agent.agent.assets import AssetLockBusy
    from agent_py_agent.agent.scheduler import repository as repository_module
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRepository,
        SchedulerStoreBusyError,
    )
    from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES

    for warm in (False, True):
        conversations, seed, options = _due_backlog(tmp_path / str(warm))
        assert seed.store_path.stat().st_size > repository_module._STORE_PAYLOAD_CACHE_MAX_BYTES
        assert options["due_index"].next_due_at() == 1000
        repository = SchedulerRepository(seed.root, **options)
        service = SchedulerService(repository, conversation_store=conversations)
        repository._release_tick_store_source()
        if warm:
            repository._tick_store_source()

        parse = repository._load_store_from_bytes_unlocked
        keys = repository_module._raw_due_rule_keys
        decodes, inspected = [], []

        def record_load(raw):
            decodes.append(len(raw))
            return parse(raw)

        def record_keys(job_id, row, now):
            inspected.append(job_id)
            return keys(job_id, row, now)

        with monkeypatch.context() as observation:
            observation.setattr(repository, "_load_store_from_bytes_unlocked", record_load)
            observation.setattr(repository_module, "_raw_due_rule_keys", record_keys)
            committed = set()
            for _ in range(96):
                previous = len(inspected)
                try:
                    service.prepare_tick_slice(
                        now=1000, deadline=runtime.time.monotonic() + 1, limit=16, notify=lambda: None,
                    )
                except (AssetLockBusy, SchedulerStoreBusyError):
                    # 使用真实截止时间，机器抢占导致的短暂锁忙由同一续点重试。
                    pass
                assert len(inspected) - previous <= STORAGE_LANE_SLICE_ENTRIES
                runs = json.loads(repository.store_path.read_bytes())["runs"]
                committed.update(row["job_id"] for row in runs.values())
                pending = conversations.wakes.pending()
                attached = [wake for wake in pending
                            if runs[wake.root_task_id]["wake_signal_id"] == wake.wake_signal_id]
                if len(committed) >= 32 and attached:
                    break
        assert len(committed) >= 32
        assert attached and len({wake.root_task_id for wake in pending}) == len(pending)
        assert len(committed) == len(runs)
        assert len(inspected) >= 2500
        assert len(decodes) <= (0 if warm else 1)


def test_due_draft_retains_page_on_contention_and_rechecks_cancellation_and_insert(tmp_path, monkeypatch):
    from threading import Event, Thread

    import pytest

    from agent_py_agent.agent.assets import AssetLockBusy
    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRepository,
        SchedulerStoreBusyError,
        scheduler_tick_deadline,
    )

    store, thread, repo = _setup(tmp_path)
    first, second = sorted(
        (_create(repo, thread.thread_id, name=name) for name in ("cancelled", "surviving")),
        key=lambda job: job["job_id"],
    )
    base = runtime.time.monotonic()
    original_encode = repo._encode_store_write
    clock = [base]

    def slow_encode(state):
        result = original_encode(state)
        clock[0] += 0.030
        return result

    with monkeypatch.context() as slow:
        slow.setattr(runtime.time, "monotonic", lambda: clock[0])
        slow.setattr(repo, "_encode_store_write", slow_encode)
        page = SchedulerTickPage(base + 0.025, limit=16)
        with scheduler_tick_deadline(page.deadline):
            assert repo.reserve_due_runs(now=1000, limit=16, page=page) == []
        assert page.resume_phase and page.after.draft is not None
    after = page.after
    prepared = [row["run_id"] for row in after.draft.reserved]
    assert not repo.queued_runs(now=1000)

    held, release = Event(), Event()

    def lock_store():
        with locked_json_path(repo.store_path):
            held.set()
            assert release.wait(5)

    worker = Thread(target=lock_store)
    worker.start()
    try:
        assert held.wait(5)
        page = SchedulerTickPage(runtime.time.monotonic() + 0.025, 16, after)
        with scheduler_tick_deadline(page.deadline), pytest.raises(SchedulerStoreBusyError) as blocked:
            repo.reserve_due_runs(now=1000, limit=16, page=page)
        assert blocked.value.error_code == "SCHEDULER_STORE_BUSY"
        assert [row["run_id"] for row in after.draft.reserved] == prepared
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()

    other = SchedulerRepository(repo.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    other.pause_job(first["job_id"], expected_version=first["version"], now=999)
    inserted = _create(other, thread.thread_id, name="new due")
    page = SchedulerTickPage(runtime.time.monotonic() + 1, 16, after)
    with scheduler_tick_deadline(page.deadline), pytest.raises(SchedulerStoreBusyError) as changed:
        repo.reserve_due_runs(now=1000, limit=16, page=page)
    assert changed.value.error_code == "SCHEDULER_STORE_CHANGED"
    assert page.after is after and after.draft is None

    page = SchedulerTickPage(runtime.time.monotonic() + 1, 16, after)
    with scheduler_tick_deadline(page.deadline):
        reserved = repo.reserve_due_runs(now=1000, limit=16, page=page)
    assert [row["job_id"] for row in reserved] == [second["job_id"]]
    assert all(row["run_id"] not in prepared for row in reserved)

    service = SchedulerService(other, conversation_store=store)
    for _ in range(48):
        try:
            service.prepare_tick_slice(now=1000, deadline=runtime.time.monotonic() + 1, limit=16, notify=lambda: None)
        except (AssetLockBusy, SchedulerStoreBusyError):
            pass
        if len(store.wakes.pending()) == 2:
            break
    wakes = store.wakes.pending()
    assert {wake.metadata["scheduler_job_id"] for wake in wakes} == {second["job_id"], inserted["job_id"]}
    assert any(wake.root_task_id == reserved[0]["run_id"] for wake in wakes)


def _compete_due_process(root, rendezvous, receipts):
    from contextlib import contextmanager

    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRepository,
        SchedulerStoreBusyError,
    )

    repo = SchedulerRepository(root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    locked = repo._owned_store_write

    @contextmanager
    def synchronize(*, asset_lock=True):
        # 两个进程在同一代、同一车道都准备成功后，才允许竞争原文件锁。
        rendezvous.wait(10)
        with locked(asset_lock=asset_lock) as admission:
            yield admission

    repo._owned_store_write = synchronize
    page = SchedulerTickPage(runtime.time.monotonic() + 15, 1)
    try:
        runs = repo.reserve_due_runs(now=1000, limit=1, page=page)
        if runs:
            receipts.put(("reserved", [run["run_id"] for run in runs]))
        else:
            # 等下一片在锁外重新准备；旧草稿没有消费原候选。
            assert page.resume_phase and page.after.draft.rebase_pending
            receipts.put(("deferred", "rebase_pending"))
    except SchedulerStoreBusyError as exc:
        receipts.put(("deferred", exc.error_code))

    # 必须在两个预约的锁作用域都退出后，才实际尝试领取。
    queued, = repo.queued_runs(now=1000)
    rendezvous.wait(10)
    repo._owned_store_write = locked
    claim = repo.claim_run(queued["run_id"], lease_seconds=30, now=1001)
    receipts.put(("claim", claim["claim_id"] if claim else ""))


def test_competing_due_drafts_and_claims_share_canonical_cas_across_processes(tmp_path):
    import multiprocessing

    _store, thread, repo = _setup(tmp_path)
    job = _create(repo, thread.thread_id, name="one due lane")
    context = multiprocessing.get_context("spawn")
    rendezvous = context.Barrier(2)
    receipts = context.Queue()
    processes = [context.Process(target=_compete_due_process, args=(repo.root, rendezvous, receipts))
                 for _ in range(2)]
    for process in processes:
        process.start()
    try:
        outcomes = [receipts.get(timeout=20) for _ in range(4)]
    finally:
        for process in processes:
            process.join(5)
            if process.is_alive():
                process.terminate()
                process.join(5)
        receipts.close()
        receipts.join_thread()
    assert [process.exitcode for process in processes] == [0, 0]
    reserved, = [value for kind, value in outcomes if kind == "reserved"]
    assert len(reserved) == 1
    assert [value for kind, value in outcomes if kind == "deferred"] == ["rebase_pending"]
    active = repo.get_active_run(reserved[0])
    assert active["job_id"] == job["job_id"] and active["status"] == "claimed"
    assert [value for kind, value in outcomes if kind == "claim" and value] == [active["claim_id"]]


def test_cold_wait_cancel_and_recovery_publish_pending_before_first_key(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRepository,
        scheduler_tick_deadline,
    )
    from agent_py_agent.agent.user_space import storage_lanes

    store, thread, repo = _setup(tmp_path)
    waiting = _waiting_run(repo, thread, name="cold waiting")
    job = _create(repo, thread.thread_id, name="cold cancel")
    cancelled = repo.reserve_manual_run(job["job_id"], now=900)["run_id"]
    repo.cancel_job_runs(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"])
    for phase, expected in (("waiting", [waiting]), ("cancel", [cancelled]), ("recover", [])):
        cold = SchedulerRepository(repo.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
        clock = [runtime.time.monotonic()]
        decodes = []
        original = cold._load_store_from_bytes_unlocked

        def slow_decode(raw):
            decodes.append(len(raw))
            result = original(raw)
            clock[0] += 0.030
            return result

        with monkeypatch.context() as controlled:
            controlled.setattr(runtime.time, "monotonic", lambda: clock[0])
            controlled.setattr(cold, "_load_store_from_bytes_unlocked", slow_decode)

            def collect(page):
                with scheduler_tick_deadline(page.deadline):
                    if phase == "waiting":
                        return list(cold.waiting_run_id_page(page))
                    if phase == "cancel":
                        return [item["run_id"] for item in cold.pending_cancellation_run_page(page)]
                    return cold.recover_interrupted_executions(now=950, page=page)

            initial = SchedulerTickPage(clock[0] + 0.025, 16)
            assert collect(initial) == []
            assert initial.after is not None and initial.examined == 0
            resumed = SchedulerTickPage(clock[0] + 0.025, 16, initial.after)
            assert collect(resumed) == expected
            assert resumed.after is None
            assert len(decodes) == 1

    cold = SchedulerRepository(repo.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    original = cold._load_store_from_bytes_unlocked
    clock = [runtime.time.monotonic()]
    with monkeypatch.context() as controlled:
        controlled.setattr(runtime.time, "monotonic", lambda: clock[0])
        controlled.setattr(cold, "_load_store_from_bytes_unlocked", slow_decode)
        controlled.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 25)
        service = SchedulerService(cold, conversation_store=store)
        assert service.tick_slice_pending()
        assert service._tick_progress.after["recover"] is not None
        service.prepare_tick_slice(now=950, deadline=clock[0] + 0.025, limit=16, notify=lambda: None)
        assert service._tick_progress.after["recover"] is None


def test_paged_recovery_revalidates_late_claim_clock_renewal(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler import repository as scheduler_repository
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRepository,
        scheduler_tick_deadline,
    )

    _store, thread, repo = _setup(tmp_path)
    job = _create(repo, thread.thread_id, name="keep renewed generation")
    run = repo.reserve_manual_run(job["job_id"], now=900)
    run_id = run["run_id"]
    claim = repo.claim_run(run_id, lease_seconds=30, now=905)
    repo.mark_run_running(run_id, claim["claim_id"], now=906)
    clock = [runtime.time.monotonic()]
    recovery_pid_checks = []
    seen = repo._claim_store_generation()

    def slow_dead(pid):
        recovery_pid_checks.append(pid)
        clock[0] += 0.030
        return "dead"

    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler_repository, "_process_state", slow_dead)
    page = SchedulerTickPage(clock[0] + 0.025, 16)
    with scheduler_tick_deadline(page.deadline):
        assert not repo.recover_interrupted_executions(now=950, page=page)
    assert len(recovery_pid_checks) == 1

    other = SchedulerRepository(repo.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    assert other.heartbeat_run(run_id, claim["claim_id"], lease_seconds=90, now=951)
    assert seen == repo._claim_store_generation()
    for _ in range(4):
        page = SchedulerTickPage(clock[0] + 0.025, 16, page.after)
        with scheduler_tick_deadline(page.deadline):
            assert not repo.recover_interrupted_executions(now=952, page=page)
    assert len(recovery_pid_checks) == 1
    assert repo.get_active_run(run_id)["claim_expires_at"] == 1041
    assert not repo.history_path.exists()


def test_bounded_history_canonical_lock_and_expired_projection_commits(tmp_path, monkeypatch, caplog):
    import json
    from threading import Event, Thread

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.scheduler import history_index
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository

    store, thread, repo = _setup(tmp_path)
    job = _create(repo, thread.thread_id, name="skipped after slice")
    service = SchedulerService(repo, conversation_store=store)
    before = repo.store_path.read_bytes()
    clock = [runtime.time.monotonic()]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    original = repo._new_history_rows_unlocked
    held, release = Event(), Event()

    def holder():
        with locked_json_path(repo.history_path):
            held.set()
            assert release.wait(5)

    worker = Thread(target=holder)

    def acquire_after_proof(records):
        rows = original(records)
        if not worker.is_alive():
            worker.start()
            assert held.wait(5)
        return rows

    def tick():
        service.prepare_tick_slice(now=1100, deadline=clock[0] + 0.025, limit=16, notify=lambda: None)

    try:
        with monkeypatch.context() as controlled:
            controlled.setattr(repo, "_new_history_rows_unlocked", acquire_after_proof)
            tick()
        assert held.is_set() and service.tick_slice_pending()
        plan = service._tick_progress.after["due"].draft
        assert plan.skipped[0]["job_id"] == job["job_id"]
        expected_id = plan.skipped[0]["run_id"]
        assert repo.store_path.read_bytes() == before and not repo.history_path.exists()
    finally:
        release.set()
        if worker.ident is not None:
            worker.join(5)
    assert not worker.is_alive()

    append_canonical = history_index.append_private_jsonl_records_unlocked

    def expire_after_append(*args, **kwargs):
        append_canonical(*args, **kwargs)
        clock[0] += 0.030

    with monkeypatch.context() as controlled:
        controlled.setattr(history_index, "append_private_jsonl_records_unlocked", expire_after_append)
        tick()
    canonical = [json.loads(line) for line in repo.history_path.read_text().splitlines()]
    assert [(row["run_id"], row["status"]) for row in canonical] == [(expected_id, "skipped")]
    assert repo.store_path.read_bytes() != before
    assert not store.wakes.pending()
    assert not any("SCHEDULER_HISTORY_PROJECTION_DEFERRED canonical=appended" in r.message for r in caplog.records)
    assert not any(r.exc_info for r in caplog.records)

    reopened = SchedulerRepository(repo.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    receipt = reopened._history_index.checkpoint()
    assert receipt.complete and receipt.cursor == repo.history_path.stat().st_size
    rows, errors = reopened.history()
    assert [row["run_id"] for row in rows] == [expected_id] and not errors
    assert len(repo.history_path.read_text().splitlines()) == 1


def test_waiting_closeout_loses_to_late_cancel_before_mutation(tmp_path, monkeypatch):
    from contextvars import Context

    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRepository,
        scheduler_tick_deadline,
    )

    store, thread, repo = _setup(tmp_path)
    run_id = _waiting_run(repo, thread, name="preserve late cancel")
    run = repo.get_active_run(run_id)
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": run_id, "goal": "wait for result"})
    store.tasks.update_status({"task_id": run_id, "status": "failed", "now": 915})
    service = SchedulerService(repo, conversation_store=store)
    other = SchedulerRepository(repo.root, owner_provider="feishu", owner_kind="user", owner_id="user-1")
    original = repo.finish_waiting_run
    interleavings = []
    stamp = runtime.time.monotonic()

    def cancel():
        job_id = run["job_id"]
        return other.cancel_job_runs(job_id, expected_version=other.get_job(job_id)["version"])

    def cancel_at_commit(*args, **kwargs):
        cancelled = Context().run(cancel)
        interleavings.append(cancelled["cancel_pending_run_ids"])
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime.time, "monotonic", lambda: stamp)
    monkeypatch.setattr(repo, "finish_waiting_run", cancel_at_commit)
    with scheduler_tick_deadline(stamp + 0.025):
        assert service.reconcile_waiting_run(run_id, now=920, include_clock=False) is None
    assert interleavings == [[run_id]]
    still_waiting = other.get_active_run(run_id)
    assert still_waiting["status"] == "waiting" and still_waiting["cancel_requested_at"]
    assert not still_waiting.get("cancel_cleanup_confirmed")
    assert other.get_job(run["job_id"])["cancel_pending_run_ids"] == [run_id]
    assert not other.history_path.exists()


def test_due_and_event_commit_after_slow_reload_with_unrelated_inserts(tmp_path, monkeypatch):
    from itertools import product

    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerRepository,
        scheduler_tick_deadline,
    )
    from agent_py_agent.tests.test_scheduler_event_sources import create, event, repository

    for phase, warm in product(("due", "event"), (False, True)):
        folder = tmp_path / phase / ("warm" if warm else "cold")
        _store, thread, due = _setup(folder / "due")
        repo = due if phase == "due" else repository(folder)
        target = (_create(repo, thread.thread_id, name=phase) if phase == "due" else create(repo))
        if phase == "event":
            assert repo.accept_source_event(event(), now=905)["subscriptions"] == 1
        other = SchedulerRepository(
            repo.root, owner_provider=repo.owner["provider"], owner_kind=repo.owner["kind"], owner_id=repo.owner["id"],
        )
        # 创建任务的仓库持有提交快照，独立读者还要经历首次慢解码。
        if not warm:
            repo, other = other, repo
        clock = [runtime.time.monotonic()]
        original_load = repo._load_store_from_bytes_unlocked
        original_encode = repo._encode_store_write
        decodes, encodes = [], []

        def decode(raw):
            decoded = original_load(raw)
            clock[0] += 0.030
            decodes.append(clock[0])
            return decoded

        def encode(store):
            encoded = original_encode(store)
            clock[0] += 0.030
            encodes.append(clock[0])
            return encoded

        pending, completed, inserted = None, [], []
        with monkeypatch.context() as controlled:
            controlled.setattr(runtime.time, "monotonic", lambda: clock[0])
            controlled.setattr(repo, "_load_store_from_bytes_unlocked", decode)
            controlled.setattr(repo, "_encode_store_write", encode)
            for tick in range(12):
                page = SchedulerTickPage(clock[0] + 0.025, 16, pending)
                with scheduler_tick_deadline(page.deadline):
                    if phase == "due":
                        completed = repo.reserve_due_runs(now=1000, limit=16, page=page)
                    else:
                        completed = repo.reserve_event_runs(now=950, limit=16, page=page)
                if completed:
                    assert clock[0] > page.deadline  # 事务中的第二次读取每次也会超过片长。
                    break
                pending = page.after
                assert pending is not None and not other.queued_runs(now=1100)
                inserted.append(_create(other, thread.thread_id, name=f"unrelated-{tick}")["job_id"])

        assert [row["job_id"] for row in completed] == [target["job_id"]]
        assert len(encodes) >= 2 and len(inserted) >= 2
        if warm:
            # 直接编码首份草稿，随后在锁外变基和锁内提交时各重载一次。
            assert len(decodes) == 2 and encodes[0] < decodes[0] < encodes[1] < decodes[1]
        else:
            assert len(decodes) >= 3 and decodes[0] < encodes[0]
        assert all(other.get_job(job_id)["job_id"] == job_id for job_id in inserted)
        assert [row["run_id"] for row in other.queued_runs(now=1100)] == [completed[0]["run_id"]]
        if phase == "event":
            assert completed[0]["event_batch"][0]["ingress_id"] == "ingress-message-1"


def test_pending_event_draft_cannot_commit_after_subscription_retirement(tmp_path, monkeypatch):
    import pytest

    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerStoreBusyError,
        scheduler_tick_deadline,
    )
    from agent_py_agent.tests.test_scheduler_event_sources import create, event, repository

    repo = repository(tmp_path)
    job = create(repo)
    assert repo.accept_source_event(event(), now=905)["subscriptions"] == 1
    clock = [runtime.time.monotonic()]
    encode = repo._encode_store_write

    def slow_encode(store):
        encoded = encode(store)
        clock[0] += 0.030
        return encoded

    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(repo, "_encode_store_write", slow_encode)
    page = SchedulerTickPage(clock[0] + 0.025, 16)
    with scheduler_tick_deadline(page.deadline):
        assert repo.reserve_event_runs(now=950, page=page) == []
    assert page.after.draft is not None
    assert repo.get_job(job["job_id"])["event_source_state"][""]["pending"]

    other = repository(tmp_path)
    previous = other.get_job(job["job_id"])
    other.pause_job(job["job_id"], expected_version=previous["version"], now=951)
    page = SchedulerTickPage(clock[0] + 0.025, 16, page.after)
    with scheduler_tick_deadline(page.deadline), pytest.raises(SchedulerStoreBusyError):
        repo.reserve_event_runs(now=952, page=page)
    assert page.after.draft is None
    assert not repo.queued_runs(now=952)
    latest = other.get_job(job["job_id"])
    assert latest["status"] == "paused"
    assert latest["event_source_state"][""]["generation"] != previous["event_source_state"][""]["generation"]
    assert not latest["event_source_state"][""]["pending"]


def test_slow_cancel_cleanup_is_recorded_next_slice_without_reexecuting(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.scheduler.control import _defer_cancel_confirmation
    from agent_py_agent.agent.settings import AgentConfig

    # 取消确认不再等于执行树已退出。用同一属主的真实监督器、任务库和执行账本给出退出证据。
    agent = SimpleAgent(AgentConfig(
        model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False,
        my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id="user-1",
    ), tmp_path)
    store, repo = agent.conversation_store, agent.scheduler_repository
    thread = store.threads.get_or_create({
        "canonical_user_id": "user-1", "channel": "feishu", "channel_conversation_id": "chat-1",
        "channel_user_id": "open-1", "owner_id": agent.home_paths.owner_id, "now": 900.0,
    })
    run_id = _waiting_run(repo, thread, name="deferred cancellation cleanup")
    run = repo.get_active_run(run_id)
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": run_id, "goal": "wait for cancellation"})
    repo.cancel_job_runs(run["job_id"], expected_version=repo.get_job(run["job_id"])["version"])
    seen = []
    clock = [runtime.time.monotonic()]

    def collect_cleanup(run):
        seen.append(run["run_id"])
        store.tasks.update_status({"task_id": run_id, "status": "cancelled"})
        clock[0] += 0.030
        assert _defer_cancel_confirmation(run, active=True)

    service = agent.scheduler_service
    service.cancellation_handler = collect_cleanup
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])

    def tick():
        service.prepare_tick_slice(now=950, deadline=clock[0] + 0.025, limit=16, notify=lambda: None)
        future = service.round_supervision.future
        if future is not None:
            future.result(timeout=5)

    tick()
    assert seen == [run_id] and service.tick_slice_pending()
    assert not repo.get_active_run(run_id).get("cancel_cleanup_confirmed")
    assert repo.get_job(run["job_id"])["cancel_pending_run_ids"] == [run_id]
    for _ in range(6):
        tick()
        if repo.get_active_run(run_id) is None:
            break
    assert seen == [run_id]
    assert repo.get_active_run(run_id) is None
    assert repo.get_job(run["job_id"])["cancel_pending_run_ids"] == []
    history, errors = repo.history(job_id=run["job_id"])
    assert not errors and [(row["run_id"], row["status"]) for row in history] == [(run_id, "cancelled")]
