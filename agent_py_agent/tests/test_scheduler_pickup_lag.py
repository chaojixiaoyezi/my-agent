"""调度准备阶段跨分片、跨 owner 的有界续跑和到期轮次语义。"""
import time

import pytest

from agent_py_agent.agent.scheduler.repository import SchedulerTickBudgetExhausted
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_conveyor_m19_segment_yield import _supervisor_with_ready_owners
from agent_py_agent.tests.test_scheduler_stall_watchdog import _tick
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case, _job_runs


def test_unvisited_owners_resume_until_one_full_idle_rotation(monkeypatch):
    supervisor, clock, events = _supervisor_with_ready_owners(monkeypatch, slots=1, owners=32)
    for scheduler in (supervisor._base_scheduler, *supervisor._owner_schedulers.values()):
        scheduler.ready_thread_ids = lambda **_: []
    supervisor.tick = supervisor._submit_ready_thread_ticks
    backoff = loops.LoopErrorBackoff()
    site = loops._LoopSite("background-main", "tick", "test", 1.0)
    # 340 个包含暂停、删除记录的键分三页。首尾 owner 都要在 60 秒内拿到第三片。
    for _ in range(3):
        for index in range(32):
            wait = loops._supervisor_tick_survives(supervisor, backoff, site)
            assert 0 < wait <= site.interval
            if index == 31:
                assert wait == site.interval
            clock[0] += wait
    assert [label for _, label in events] == ["base", *supervisor._owner_schedulers] * 3
    assert clock[0] < 60


@pytest.mark.parametrize("owner", OWNERS)
def test_exhausted_cancel_slice_cannot_starve_due_and_dispatch(tmp_path, owner, monkeypatch):
    agent, repo, job = _case(tmp_path, owner)
    attempts = []

    def exhausted(page):
        attempts.append(page.after)
        raise SchedulerTickBudgetExhausted("本片已用尽", error_code="SCHEDULER_TICK_BUDGET_EXHAUSTED")

    monkeypatch.setattr(repo, "pending_cancellation_run_page", exhausted)
    # 每片只结清已提交的监督页，八片内仍必须走完预留和派发。
    _tick(agent, job["next_run_at"], steps=8)
    assert len(attempts) >= 2
    (run,) = _job_runs(repo, job["job_id"])
    assert run["wake_signal_id"] and run["scheduled_for"] == job["next_run_at"]


def _background_scheduler(agent):
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )

    store = agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=agent.delivery_service)
    return BackgroundMainAgentScheduler({"runtime": runtime, "store": store})


def _foreground(store, thread):
    from agent_py_agent.agent.conversation.run_claim import (
        ConversationRunLaneRequest,
        conversation_run_lane,
    )

    return conversation_run_lane(ConversationRunLaneRequest(
        store=store, thread_id=thread, claim_task_id="foreground", reason="user_input",
        carries_user_input=True, recover_same_task_only=True, lease_seconds=3600,
        heartbeat_interval_seconds=300, interrupt_check=lambda: False,
    ))


@pytest.mark.parametrize("owner", OWNERS)
def test_pinned_user_turn_preserves_due_wake_without_claim_churn(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    store = agent.conversation_store
    scheduler = _background_scheduler(agent)
    now = job["next_run_at"]
    agent.scheduler_service.enqueue_ready_runs(now=now)
    (run,) = _job_runs(repo, job["job_id"])
    now = max(now, run["dispatch_after"])
    agent.scheduler_service.enqueue_ready_runs(now=now)
    thread = run["thread_id"]
    with _foreground(store, thread) as holder:
        for step in range(3):
            assert scheduler.tick_thread(thread, now=now + step) == []
        pending = repo.get_active_run(run["run_id"])
        assert pending["claim_epoch"] == 0 and not pending["started_at"]
        assert thread not in scheduler.ready_thread_ids(now=now + 3)
    # 车道已退出时任务仍钉住；同 Gateway 一样，由请求终态按原 claim 释放。
    assert thread not in scheduler.ready_thread_ids(now=now + 4)
    assert store.claims.finish({"thread_id": thread, "claim_id": holder["claim_id"], "status": "finished"})
    wake = store.wakes.pending_one(pending["wake_signal_id"])
    assert thread in scheduler.ready_thread_ids(now=now + 4)
    assert agent.scheduler_service.claim_wake(wake, now=now + 4).status == "claimed"
    assert agent.scheduler_service.claim_wake(wake, now=now + 4).status == "busy"


def _interval(repo, job, seconds, grace):
    return repo.update_job(job["job_id"], expected_version=job["version"], now=900, patch={
        "schedule": {"kind": "every", "every_seconds": seconds, "anchor_at": 1000, "timezone": "UTC"},
        "misfire_grace_seconds": grace,
    })


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("seconds,grace,now,slot", [
    (600, 300, 1300, 1000), (60, 60, 1121, 1120), (600, 300, 1601, 1600),
])
def test_late_interval_keeps_one_current_slot_without_drift(tmp_path, owner, seconds, grace, now, slot):
    _, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, seconds, grace)
    assert job["next_run_at"] == 1000 and job["policy"]["misfire"] == "skip"
    (run,) = repo.reserve_due_runs(now=now, limit=1)
    assert run["scheduled_for"] == slot and run["dispatch_after"] == now
    assert repo.get_job(job["job_id"])["next_run_at"] == slot + seconds
    assert not repo.reserve_due_runs(now=now + 1)
    history, errors = repo.history(job_id=job["job_id"])
    assert not errors
    assert [(row["scheduled_for"], row["error_code"]) for row in history] == (
        [] if slot == 1000 else [(1000, "SCHEDULER_MISFIRE_GRACE_EXPIRED")]
    )


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("cause", ["queued", "grace"])
def test_ambiguous_delay_stays_silent_and_recovers_on_time(tmp_path, owner, cause):
    from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import _notices

    agent, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, 60, 60 if cause == "queued" else 5)
    scheduler = _background_scheduler(agent)

    def advance(now, steps):
        _tick(agent, now, steps=steps)
        for signal in agent.conversation_store.wakes.pending():
            if signal.metadata.get("scheduler_attention_delivery"):
                assert signal.thread_id in scheduler.ready_thread_ids(now=now)
                assert scheduler.tick_thread(signal.thread_id, now=now) == []

    if cause == "queued":
        agent.scheduler_service.enqueue_ready_runs(now=1000)
        (run,) = _job_runs(repo, job["job_id"])
    else:
        for now in (1006, 1066):
            assert not repo.reserve_due_runs(now=now)
    with _foreground(agent.conversation_store, job["thread_id"]):
        advance(1119, 4)
        assert not _notices(agent, job)
        if cause == "grace":
            assert not repo.reserve_due_runs(now=1126)
        advance(1181 if cause == "queued" else 1126, 6)
        assert repo.get_job(job["job_id"])["attention"]["pickup_delay"]["count"] == 3
        assert not _notices(agent, job)
        advance(1306, 6)
    assert not _notices(agent, job)
    current = repo.get_job(job["job_id"])
    assert current["status"] == "active" and not current["consecutive_failures"]
    if cause == "queued":
        (pending,) = _job_runs(repo, job["job_id"])
        assert pending["run_id"] == run["run_id"] and not pending["started_at"]
        wake = agent.conversation_store.wakes.pending_one(pending["wake_signal_id"])
        claim = agent.scheduler_service.claim_wake(wake, now=1307).claim
        repo.mark_run_running(pending["run_id"], claim.claim_id, now=1307)
        agent.scheduler_service.finish(claim, status="done", now=1308)
        assert not repo.reserve_due_runs(now=1309)
        assert repo.get_job(job["job_id"])["next_run_at"] == 1360
    else:
        # 如期启动一轮后重新计数；再漏跑也不能推断用户应该修改间隔。
        now = current["next_run_at"]
        assert now > 1306
        agent.scheduler_service.enqueue_ready_runs(now=now)
        (run,) = _job_runs(repo, job["job_id"])
        assert run["scheduled_for"] == now
        wake = agent.conversation_store.wakes.pending_one(run["wake_signal_id"])
        claim = agent.scheduler_service.claim_wake(wake, now=now).claim
        repo.mark_run_running(run["run_id"], claim.claim_id, now=now)
        agent.scheduler_service.finish(claim, status="done", now=now + 1)
        for step in range(1, 4):
            assert not repo.reserve_due_runs(now=now + 60 * step + 6)
        advance(now + 190, 6)
        assert repo.get_job(job['job_id'])['attention']['pickup_delay']['count'] == 3
        assert not _notices(agent, job)


@pytest.mark.parametrize("owner", OWNERS)
def test_supervision_commit_does_not_skip_due_phase(tmp_path, owner, monkeypatch):
    from threading import Event, get_ident

    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest

    agent, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, 60, 60)
    service = agent.scheduler_service
    service.enqueue_ready_runs(now=1000)
    second, _ = repo.create_job(SchedulerJobCreateRequest(
        name="另一计划", prompt="检查", thread_id=job["thread_id"], now=1100,
        source_thread_id=job["source_thread_id"], creator=job["creator"],
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1180, "timezone": "UTC"},
    ))
    entered, release = Event(), Event()
    write, main = repo._write_store_unlocked, get_ident()

    def hold_observation(*args, **kwargs):
        if get_ident() != main:
            entered.set()
            assert release.wait(10)
        return write(*args, **kwargs)

    monkeypatch.setattr(repo, "_write_store_unlocked", hold_observation)

    def tick():
        service.prepare_tick_slice(now=1180, deadline=time.monotonic() + 1, limit=16, notify=lambda: None)

    try:
        tick()
        assert entered.wait(5)
        for _ in range(3):
            tick()
        assert "due" not in service._tick_progress._phase_waits
    finally:
        release.set()
        service.round_supervision.future.result(timeout=10)
    for _ in range(4):
        tick()
    (run,) = _job_runs(repo, second["job_id"])
    assert run["wake_signal_id"] and run["scheduled_for"] == 1180


def _start_due(agent, run, now):
    wake = agent.conversation_store.wakes.pending_one(run["wake_signal_id"])
    claim = agent.scheduler_service.claim_wake(wake, now=now).claim
    assert claim and claim.run_id == run["run_id"]
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=now)
    return claim


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("misfire,start,end,advanced,following", [
    ("skip", 1110, 1115, 1120, 1120),
    ("skip", 1118, 1123, 1120, 1180),
    # 显式合并原本已覆盖宽限外的积压，不能在处理普通排队时退化。
    ("coalesce", 1121, 1125, 1180, 1180),
])
def test_released_due_covers_wait_and_execution_once(tmp_path, owner, misfire, start, end, advanced, following):
    agent, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, 60, 60)
    if misfire != job["policy"]["misfire"]:
        job = repo.update_job(job["job_id"], expected_version=job["version"], now=901,
                              patch={"policy": {"misfire": misfire}})
    service, scheduler = agent.scheduler_service, _background_scheduler(agent)
    service.enqueue_ready_runs(now=1000)
    (run,) = _job_runs(repo, job["job_id"])
    thread = run["thread_id"]  # 每个任务在自己的会话里跑；占住的就是它。
    with _foreground(agent.conversation_store, thread) as holder:
        assert scheduler.tick_thread(thread, now=start - 1) == []
    assert agent.conversation_store.claims.finish({
        "thread_id": thread, "claim_id": holder["claim_id"], "status": "finished", "now": start})
    assert thread in scheduler.ready_thread_ids(now=start)
    claim = _start_due(agent, run, start)
    at_start = repo.get_job(job["job_id"])["next_run_at"]
    service.finish(claim, status="done", now=end)
    after = repo.get_job(job["job_id"])
    immediate = [r["scheduled_for"] for r in repo.reserve_due_runs(now=end + .1)]
    assert (at_start, after["next_run_at"], immediate) == (advanced, following, [])
    assert after["schedule"] == job["schedule"] and after["run_count"] == 1
    (fresh,) = repo.reserve_due_runs(now=following)
    assert fresh["scheduled_for"] == following and fresh["run_id"] != run["run_id"]
    assert not repo.reserve_due_runs(now=following)


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("seconds,grace", [(600, 300), (3600, 1800), (86400, 7200)])
def test_first_interval_expires_before_next_slot(tmp_path, owner, seconds, grace):
    agent, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, seconds, grace)
    next_slot = 1000 + seconds
    service = agent.scheduler_service
    assert not service.enqueue_ready_runs(now=next_slot - 1)
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors and [(r["scheduled_for"], r["error_code"]) for r in rows] == [
        (1000, "SCHEDULER_MISFIRE_GRACE_EXPIRED")]
    assert repo.get_job(job["job_id"])["next_run_at"] == next_slot
    service.enqueue_ready_runs(now=next_slot)
    (run,) = _job_runs(repo, job["job_id"])
    assert run["scheduled_for"] == next_slot
    assert run["thread_id"] in _background_scheduler(agent).ready_thread_ids(now=next_slot)


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("holder", ["admitted", "pinned", "user_input"])
def test_foreground_outside_local_registry_keeps_original_wake(tmp_path, owner, holder):
    import json
    from dataclasses import asdict

    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id
    from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery

    agent, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, 60, 60)
    agent.config.enable_tools = False
    agent.backend = _Backend()
    agent.delivery_service = _RetryDelivery()
    agent.delivery_service.status = "sent"
    store, scheduler = agent.conversation_store, _background_scheduler(agent)
    agent.scheduler_service.enqueue_ready_runs(now=1000)
    (run,) = _job_runs(repo, job["job_id"])
    thread = run["thread_id"]
    if holder == "admitted":
        paths = gateway_paths(agent)
        ensure_gateway_folders(paths)
        request = paths.inbox / "opening.json"
        request.write_text(json.dumps({
            "id": request.stem, "prompt": "继续", "conversation": {"thread_id": thread},
            REQUEST_OWNER_KEY: asdict(owner_identity_from_owner_id(agent.home_paths.owner_id)),
        }), encoding="utf-8")
        active = claim_request(paths, request)
        assert active is not None
    else:
        # 直接走持久车道，模拟另一个进程或恢复时没有进程内登记的前台。
        pinned = holder == "pinned"
        active = store.claims.acquire({
            "thread_id": thread, "task_id": "gateway:opening" if pinned else "foreground",
            "reason": "gateway_foreground_turn" if pinned else "user_input",
            "recover_same_task_only": pinned, "now": 999, "lease_seconds": 3600,
        })
        assert active
    ready = thread in scheduler.ready_thread_ids(now=1000)
    epochs = []
    for step in range(4):
        reports = scheduler.tick_thread(thread, now=1000 + step)
        pending = repo.get_active_run(run["run_id"])
        assert not reports and pending and not pending["started_at"]
        epochs.append(pending["claim_epoch"])
    assert (ready, epochs) == (False, [0] * 4)
    if holder == "admitted":
        active.path.replace(paths.done / active.path.name)
    else:
        assert store.claims.finish({"thread_id": thread, "claim_id": active["claim_id"],
                                    "status": "finished", "now": 1004})
    assert thread in scheduler.ready_thread_ids(now=1005)
    scheduler.tick_thread(thread, now=1005)
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors and [(r["run_id"], r["status"]) for r in rows] == [(run["run_id"], "done")]
    assert len(agent.backend.prompts) == 1


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("jitter", [0, 29])
def test_healthy_dispatch_clears_delay_even_with_strict_grace_or_jitter(tmp_path, owner, jitter, monkeypatch):
    from agent_py_agent.agent.scheduler import schedule

    agent, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, 60, 60 if jitter else 0)
    if jitter:
        monkeypatch.setattr(schedule, "monitor_jitter_seconds", lambda *args, **kwargs: jitter)
        job = repo.update_job(job["job_id"], expected_version=job["version"], now=900, patch={
            "execution_target": {"kind": "script", "asset_id": "monitor", "pinned_version": 1}})
    service, scheduler = agent.scheduler_service, _background_scheduler(agent)
    streaks = []
    for step in range(7):
        slot = 1000 + 60 * step
        service.enqueue_ready_runs(now=slot)
        if jitter:
            assert not _job_runs(repo, job["job_id"])[0]["wake_signal_id"]
            service.enqueue_ready_runs(now=slot + jitter)
        (run,) = _job_runs(repo, job["job_id"])
        start = slot + (59.5 if step < 3 else jitter + (1.1 if jitter else .02))
        assert run["thread_id"] in scheduler.ready_thread_ids(now=start)
        claim = _start_due(agent, run, start)
        service.finish(claim, status="done", now=start + .1)
        attention = repo.get_job(job["job_id"]).get("attention") or {}
        streaks.append((attention.get("pickup_delay") or {}).get("count", 0))
        assert not any(n["event"] == "pickup_delay" for n in attention.get("notices", ()))
    assert streaks == [1, 2, 3, 0, 0, 0, 0]
    assert not any(n["event"] == "pickup_delay" for n in attention.get("notices", ()))
