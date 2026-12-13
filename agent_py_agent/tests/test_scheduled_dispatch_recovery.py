"""同一调度轮次的让行、停止和重核；只用合成运行账、进程事实和本地唤醒。"""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import runtime, task_resources
from agent_py_agent.agent.scheduler import control, dispatch
from agent_py_agent.agent.scheduler.monitor_attention import CANCEL_UNCONFIRMED_CODE
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.tests.test_scheduled_claim_convergence import (
    _cancelled,
    _claim,
    _closed,
    _sweep,
)
from agent_py_agent.tests.test_scheduled_claim_convergence import case as case
from agent_py_agent.tests.test_scheduled_dispatch_edges import projection_clock as projection_clock


@pytest.fixture
def round_case(case, tmp_path, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger=task_resources.__name__)
    c = case
    c.agent = SimpleNamespace(
        conversation_store=c.store, scheduler_repository=c.repo, scheduler_service=c.service,
        subagents=SimpleNamespace(runtime_db=c.db), subagent_runs_for_request=lambda *_a, **_kw: [],
        home_paths=SimpleNamespace(owner_home_dir=tmp_path, owner_id=c.repo.owner["id"]),
    )
    c.service.round_supervision = SimpleNamespace(agent=c.agent)
    c.live = False
    monkeypatch.setattr(task_resources, "round_process_facts", lambda *_a: (c.live, c.live, []))
    c.notices = []
    publish = dispatch._AttentionWake.publish

    def observe(wake, service, **kwargs):
        c.notices.append(wake.job_id)
        return publish(wake, service, **kwargs)

    monkeypatch.setattr(dispatch._AttentionWake, "publish", observe)
    return c


def _change(c, **fields):
    # 模拟已持久化的在途收据或旧版形状；状态变更仍由被测入口完成。
    with c.repo._mutation_scope() as (store, admission):
        store["runs"][c.key].update(fields)
        c.repo._write_store_unlocked(store, admission)


@pytest.mark.parametrize("outcome", ["cancelled", "blocked", "busy"])
def test_retired_resume_returns_its_claim_and_never_fabricates_success(round_case, monkeypatch, outcome):
    c = round_case
    first = _claim(c)
    c.repo.mark_run_running(c.key, first.claim_id, now=1002)
    assert c.service.release(first, now=1003)
    claim = c.service.claim_wake(c.signal, now=1004, lease_seconds=10).claim
    assert claim.run["started_at"] == 1002
    scheduler = runtime.BackgroundMainAgentScheduler({
        "runtime": runtime.BackgroundMainAgentRuntime(agent=c.agent, store=c.store),
        "store": c.store, "scheduler_service": c.service,
    })

    def retire(_deps, request):
        assert request["task_id"] == c.key
        status = "cancelled" if outcome == "busy" else outcome
        c.store.tasks.update_status({"task_id": c.key, "status": status, "expected_status": "active"})
        c.store.wakes.mark_handled(c.signal.wake_signal_id, now=1005)
        c.live = outcome == "busy"

    monkeypatch.setattr(runtime.background_claim, "run_claimed", retire)
    result = runtime._execute_wake_signal(scheduler, c.signal, lifecycle_reason=c.signal.reason,
                                          reason=c.signal.reason, claim=claim, now=1005)
    if outcome == "busy":
        row = c.repo.get_active_run(c.key)
        assert not result.terminal and row["status"] == "waiting" and not row["claim_id"]
        assert not c.service.reconcile_waiting_run(c.key, now=1006)
        c.live = False
        assert c.service.reconcile_waiting_run(c.key, now=1007)
    else:
        assert result.terminal and c.notices == [c.job]
    assert _closed(c, "failed" if outcome == "blocked" else "cancelled")["started_at"] == 1002


@pytest.mark.parametrize("release", [False, True])
def test_open_effect_never_becomes_a_clean_cancel(round_case, release):
    c = round_case
    claim = _cancelled(c, confirmed=True)
    _change(c, pending_effects={"model:turn": "receipt-pending"})
    if release:
        assert c.service.release(claim, now=1005)
    _sweep(c, "page", 1012)
    row = _closed(c, "unknown")
    assert row["error_code"] == CANCEL_UNCONFIRMED_CODE and row["reexecutable"] is False
    assert row["cancel_cleanup_confirmed"] is False and row["pending_effects"]
    assert c.key in c.repo.get_job(c.job)["cancel_pending_run_ids"]
    c.repo.record_cancel_cleanup(c.key, confirmed=True)
    assert c.key in c.repo.get_job(c.job)["cancel_pending_run_ids"]


@pytest.mark.parametrize("active", ["main", "child", "process"])
@pytest.mark.parametrize("confirmed", [False, True])
def test_expired_stop_keeps_lane_until_every_execution_exits(round_case, active, confirmed):
    c = round_case
    main = c.db.record_run_creation(owner_id=c.repo.owner["id"], conversation_task_id=c.key,
                                    thread_id=c.thread, run_id=c.key, role="main")
    held = main
    if active == "child":
        held = c.db.record_run_creation(owner_id=c.repo.owner["id"], conversation_task_id=c.key,
                                        thread_id=c.thread, run_id="sample-child", role="child", parent_run_id=c.key)
        assert held["task_run_id"] == main["task_run_id"]
    if active != "main":
        c.db.settle_agent_run(agent_run_id=main["agent_run_id"], attempt_id=main["attempt_id"], status="cancelled")
    c.live = active == "process"
    claim = _cancelled(c, confirmed=confirmed)
    _sweep(c, "page", 1012)
    row = c.repo.get_active_run(c.key)
    assert row is not None and row["status"] == "waiting" and not row["claim_id"]
    assert not c.service.release(claim, now=1013)
    assert not c.service.reconcile_waiting_run(c.key, now=1014)
    assert not c.repo.reserve_due_runs(now=1600)
    assert c.key in c.repo.get_job(c.job)["cancel_pending_run_ids"]
    if not confirmed:
        # 停止重试到上限且已扣留过一次：如实按未确认结清（main 自愈，12-12 P0），不再无限等待执行退出。
        outcome = dispatch.settle_unconfirmed_cancellation(
            c.agent, c.repo, row, attempts=8, held=True, processes_confirmed=not c.live, now=1610)
        assert outcome.get("settled") is True
        terminal = _closed(c, "unknown")
        assert terminal["error_code"] == CANCEL_UNCONFIRMED_CODE and terminal["reexecutable"] is False
        return
    if active != "process":
        assert c.db.get_attempt(held["attempt_id"])["status"] == "running"
        c.db.settle_agent_run(agent_run_id=held["agent_run_id"], attempt_id=held["attempt_id"], status="cancelled")
    c.live = False
    c.repo.record_cancel_cleanup(c.key, confirmed=True)
    c.service.reconcile_waiting_run(c.key, now=1611)
    _closed(c, "cancelled")
    assert c.db.get_task_run(main["task_run_id"])["closed_at"] > 0


def test_heartbeat_retry_counts_only_start_errors_across_yields(round_case, monkeypatch):
    c = round_case
    assert c.service.release(_claim(c), now=1002)
    scheduler = SimpleNamespace(store=c.store, scheduler_service=c.service, claim_ttl_seconds=10)
    clock = [1003]
    monkeypatch.setattr(runtime, "_EXPLICIT_BACKGROUND_CLOCK", SimpleNamespace(get=lambda: False))
    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: clock[0]))

    def fail():
        raise RuntimeError("synthetic heartbeat")

    monkeypatch.setattr(c.service, "heartbeat", lambda *a, **kw: SimpleNamespace(start=fail))
    for instant in (1003, 1006):
        clock[0] = instant
        with pytest.raises(RuntimeError, match="synthetic heartbeat"):
            runtime._claim_scheduler_wake(scheduler, c.signal, now=999)
        if instant == 1003:
            row = c.repo.get_active_run(c.key)
            assert row and row["status"] == "queued" and row["claim_epoch"] == 2
            assert row["updated_at"] == 1003
            another = c.service.claim_wake(c.signal, now=1004).claim
            assert c.service.release(another, now=1005)
    row = _closed(c, "failed")
    assert row["ended_at"] == 1006 and row["error_code"] == "SCHEDULER_HEARTBEAT_START_FAILED"
    assert c.notices == [c.job] and c.store.wakes.pending_one(c.signal.wake_signal_id) is None


def test_recover_selected_monitor_consumes_only_expired_start(round_case):
    c = round_case
    untouched = _claim(c)
    local = c.repo.owner["provider"] == "local"
    actor = None if local else SimpleNamespace(channel="feishu", actor_id="ou_example", owner_id=c.repo.owner["id"])
    job, _ = c.repo.create_job(SchedulerJobCreateRequest(
        name="待恢复轮次", prompt="合成任务", thread_id=c.thread,
        creator={"local": True} if local else {"channel": actor.channel, "actor_id": actor.actor_id},
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"},
        source_request_id="other", misfire_grace_seconds=60, now=900,
    ))
    c.service.enqueue_ready_runs(now=1000)
    signal, = [item for item in c.store.wakes.pending() if item.metadata.get("scheduler_job_id") == job["job_id"]]
    for now in (1001, 1013):
        row = c.repo.claim_run(signal.root_task_id, now=now, lease_seconds=10, wake_signal_id=signal.wake_signal_id)
        result = control.recover_monitor(c.agent, c.repo, job["job_id"], c.repo.get_job(job["job_id"])["version"],
                                         actor=actor)
        assert result["recovered_run_ids"] == [row["run_id"]]
        if now == 1001:
            # 证明未开工：本人恢复先沿原信封交回重派一次，不结清、不提醒。
            queued = c.repo.get_active_run(row["run_id"])
            assert queued["status"] == "queued" and queued["start_redispatched_at"] and not c.repo.history()[0]
    assert result["runs"] == []
    assert c.repo.get_active_run(c.key)["claim_id"] == untouched.claim_id
    assert c.notices[-1:] == [job["job_id"]]
    assert c.repo.history(job_id=job["job_id"])[0][0]["error_code"] == "SCHEDULER_START_TIMEOUT"


@pytest.mark.parametrize("lost", ["runtime", "process", "source"])
def test_incomplete_exit_facts_retain_waiting_even_when_stop_was_acknowledged(round_case, monkeypatch, lost):
    c = round_case
    _cancelled(c, confirmed=True)
    if lost == "source":
        c.service.round_supervision = None
    elif lost == "runtime":
        c.agent.subagents.runtime_db = None
    else:
        def incomplete(*args):
            raise task_resources.PartialEvidence("incomplete")

        monkeypatch.setattr(task_resources, "round_process_facts", incomplete)
    _sweep(c, "page", 1012)
    parked = c.repo.get_active_run(c.key)
    assert parked and parked["status"] == "waiting" and parked["cancel_cleanup_confirmed"] is True
    generation = c.repo._claim_store_generation()
    assert not c.service.reconcile_waiting_run(c.key, now=1013)
    assert c.repo._claim_store_generation() == generation
    assert c.service.claim_wake(c.signal, now=1014).status != "claimed"
    assert not dispatch.settle_unconfirmed_cancellation(
        c.agent, c.repo, parked, attempts=10, held=True, processes_confirmed=True, now=1015).get("settled")
    assert c.repo.get_active_run(c.key) == parked and c.repo.history() == ([], [])


@pytest.mark.parametrize("phase", ["claimed", "dead", "renewed", "retry"])
def test_cancelled_handoff_uses_the_exact_expired_generation(round_case, monkeypatch, phase):
    from agent_py_agent.agent.scheduler import repository

    c = round_case
    claim = _cancelled(c, confirmed=False)
    if phase == "claimed":
        _change(c, status="claimed")
    elif phase == "dead":
        monkeypatch.setattr(repository, "_runner_liveness", lambda _run: "dead")
    elif phase == "renewed":
        original = c.repo.release_run_claim

        def renew(*args, **kwargs):
            assert c.repo.heartbeat_run(c.key, claim.claim_id, lease_seconds=60, now=1012)
            return original(*args, **kwargs)

        monkeypatch.setattr(c.repo, "release_run_claim", renew)
    else:
        c.service.cancellation_handler = lambda row: None
    c.live = phase != "retry"
    _sweep(c, "direct" if phase == "dead" else "page", 1012)
    row = c.repo.get_active_run(c.key)
    if phase == "renewed":
        assert row["claim_id"] == claim.claim_id and row["claim_expires_at"] > 1012
    else:
        assert row["status"] == "waiting" and not row["claim_id"]
        assert c.service.claim_wake(c.signal, now=1013).status != "claimed"
    assert c.repo.history() == ([], [])


def test_unverified_projection_is_not_empty_and_next_complete_sweep_can_close(round_case, monkeypatch, projection_clock):
    from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError

    c = round_case
    claim = _cancelled(c, confirmed=True)
    _change(c, pending_effects={"model:turn": "receipt-pending"})
    assert c.service.release(claim, now=1005)
    original = task_resources.RuntimeRepository._runtime_connection
    reads = []

    def unavailable(repo, *, deadline=None):
        if repo.read_only and repo.db_path == c.db.db_path:
            reads.append(deadline)
            if len(reads) <= 3:
                # 让第一次打开确实耗时；重试若重置总预算，两个截止点就不再相同。
                projection_clock.now += 0.01
                raise ProjectionReadUnavailableError("synthetic change", reason="projection_generation_changed")
        return original(repo, deadline=deadline)

    monkeypatch.setattr(task_resources.RuntimeRepository, "_runtime_connection", unavailable)
    first = projection_clock.now + task_resources.EVIDENCE_DB_WAIT_SECONDS
    _sweep(c, "page", 1012)
    assert c.repo.get_active_run(c.key)["status"] == "waiting" and c.repo.history() == ([], [])
    assert reads == [first, first]
    second = projection_clock.now + task_resources.EVIDENCE_DB_WAIT_SECONDS
    _sweep(c, "page", 1013)
    assert reads == [first, first, second, second]
    assert _closed(c, "unknown")["cancel_cleanup_confirmed"] is False


def test_elapsed_snapshot_budget_never_starts_a_second_open(round_case, monkeypatch, projection_clock):
    from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError

    c = round_case
    _cancelled(c, confirmed=False)
    reads = []

    def timeout(*, deadline):
        reads.append(deadline)
        projection_clock.now = deadline
        raise ProjectionReadUnavailableError("synthetic timeout", reason="projection_read_deadline")

    monkeypatch.setattr(task_resources, "RuntimeRepository", lambda *_a, **_kw: SimpleNamespace(_runtime_connection=timeout))
    _sweep(c, "page", 1012)
    assert reads == [20.0 + task_resources.EVIDENCE_DB_WAIT_SECONDS]
    assert c.repo.get_active_run(c.key)["status"] == "waiting" and c.repo.history() == ([], [])


def test_read_expiring_after_query_defers_the_same_waiting_run(round_case, monkeypatch, projection_clock, caplog):
    c = round_case
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    before = c.repo.get_active_run(c.key)
    assert before["status"] == "waiting" and not before["claim_id"]
    generation = c.repo._claim_store_generation()
    original = task_resources.RuntimeRepository._runtime_connection
    reads = []

    @contextmanager
    def expire_on_exit(repo, *, deadline=None):
        with original(repo, deadline=deadline) as conn:
            yield conn
            if repo.read_only and repo.db_path == c.db.db_path:
                reads.append(deadline)
                if len(reads) == 1:
                    projection_clock.now = deadline

    monkeypatch.setattr(task_resources.RuntimeRepository, "_runtime_connection", expire_on_exit)
    first = projection_clock.now + task_resources.EVIDENCE_DB_WAIT_SECONDS
    _sweep(c, "page", 1006)
    assert reads == [first] and "reason=projection_read_deadline" in caplog.text
    assert c.repo.get_active_run(c.key) == before and c.repo.history() == ([], [])
    assert c.repo._claim_store_generation() == generation
    _sweep(c, "page", 1007)
    assert reads == [first, first + task_resources.EVIDENCE_DB_WAIT_SECONDS]
    assert _closed(c, "cancelled")["cancel_cleanup_confirmed"] is True


@pytest.mark.parametrize("source", ["main", "process"])
def test_released_stop_reopens_existing_retry_on_positive_live_evidence(round_case, source):
    c = round_case
    main = None
    if source == "main":
        main = c.db.record_run_creation(owner_id=c.repo.owner["id"], conversation_task_id=c.key,
                                        thread_id=c.thread, run_id=c.key, role="main")
    else:
        c.live = True
    claim = _cancelled(c, confirmed=True)
    assert c.service.release(claim, now=1005)
    calls = []

    def complete(row):
        assert row["status"] == "waiting" and row["cancel_cleanup_confirmed"] is False
        calls.append(row["run_id"])
        if main:
            c.db.settle_agent_run(agent_run_id=main["agent_run_id"], attempt_id=main["attempt_id"], status="cancelled")
        c.live = False
        c.repo.record_cancel_cleanup(row["run_id"], confirmed=True)

    c.service.cancellation_handler = complete
    dispatch._retry_cancellations(c.service)
    assert not calls
    assert not c.service.reconcile_waiting_run(c.key, now=1012)
    assert not c.repo.reserve_due_runs(now=1600)
    assert c.key in c.repo.get_job(c.job)["cancel_pending_run_ids"]
    dispatch._retry_cancellations(c.service)
    assert calls == [c.key]
    assert c.service.reconcile_waiting_run(c.key, now=1611)
    assert _closed(c, "cancelled")["cancel_cleanup_confirmed"] is True
    dispatch._retry_cancellations(c.service)
    assert calls == [c.key] and c.key not in c.repo.get_job(c.job).get("cancel_pending_run_ids", ())

@pytest.mark.parametrize("changed", ["receipt", "row", "settled"])
def test_live_observation_cannot_reopen_a_newer_confirmation_or_terminal(round_case, monkeypatch, changed):
    c = round_case
    assert c.service.release(_cancelled(c, confirmed=True), now=1005)
    before = c.repo.get_active_run(c.key)
    c.live = True
    original = c.repo.record_cancel_cleanup
    checks = []

    def refresh(key, **kwargs):
        assert key == c.key and kwargs["confirmed"] is False
        if changed == "receipt":
            original(key, confirmed=True)
            assert c.repo.get_active_run(key) == before
        elif changed == "row":
            _change(c, waiting_since=1010)
        else:
            c.live = False
            assert c.service.reconcile_waiting_run(key, now=1012)
        checks.append(c.repo._claim_store_generation())
        return original(key, **kwargs)

    monkeypatch.setattr(c.repo, "record_cancel_cleanup", refresh)
    assert not c.service.reconcile_waiting_run(c.key, now=1011)
    assert checks == [c.repo._claim_store_generation()]
    if changed == "settled":
        assert _closed(c, "cancelled")["cancel_cleanup_confirmed"] is True
    else:
        current = c.repo.get_active_run(c.key)
        assert current["status"] == "waiting" and current["cancel_cleanup_confirmed"] is True
        assert c.key in c.repo.get_job(c.job)["cancel_pending_run_ids"]
