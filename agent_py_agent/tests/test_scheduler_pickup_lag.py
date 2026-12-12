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
