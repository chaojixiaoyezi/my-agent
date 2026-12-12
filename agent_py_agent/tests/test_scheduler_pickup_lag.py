"""调度准备阶段跨分片、跨 owner 的有界续跑和到期轮次语义。"""
import time

import pytest

from agent_py_agent.agent.scheduler.repository import SchedulerTickBudgetExhausted
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_conveyor_m19_segment_yield import _supervisor_with_ready_owners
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
    service = agent.scheduler_service
    for _ in range(8):
        service.prepare_tick_slice(now=job["next_run_at"], deadline=time.monotonic() + 1, limit=16, notify=lambda: None)
    assert len(attempts) >= 2
    (run,) = _job_runs(repo, job["job_id"])
    assert run["wake_signal_id"] and run["scheduled_for"] == job["next_run_at"]


@pytest.mark.parametrize("owner", OWNERS)
def test_pinned_user_turn_preserves_due_wake_without_claim_churn(tmp_path, owner):
    from agent_py_agent.agent.conversation import BackgroundMainAgentRuntime, BackgroundMainAgentScheduler
    from agent_py_agent.agent.conversation.run_claim import ConversationRunLaneRequest, conversation_run_lane

    agent, repo, job = _case(tmp_path, owner)
    store = agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=agent.delivery_service)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    now = job["next_run_at"]
    agent.scheduler_service.enqueue_ready_runs(now=now)
    (run,) = _job_runs(repo, job["job_id"])
    now = max(now, run["dispatch_after"])
    agent.scheduler_service.enqueue_ready_runs(now=now)
    thread = run["thread_id"]
    with conversation_run_lane(ConversationRunLaneRequest(
        store=store, thread_id=thread, claim_task_id="foreground", reason="user_input",
        carries_user_input=True, recover_same_task_only=True, lease_seconds=3600,
        heartbeat_interval_seconds=300, interrupt_check=lambda: False,
    )):
        for step in range(3):
            assert scheduler.tick_thread(thread, now=now + step) == []
        pending = repo.get_active_run(run["run_id"])
        assert pending["claim_epoch"] == 0 and not pending["started_at"]
        assert thread not in scheduler.ready_thread_ids(now=now + 3)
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
@pytest.mark.parametrize("seconds,grace,now,slot", [(600, 300, 1301, 1000), (60, 60, 1121, 1120)])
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
