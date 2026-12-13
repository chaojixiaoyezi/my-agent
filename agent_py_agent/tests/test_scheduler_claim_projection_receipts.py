"""用同一条合成唤醒模拟到期投影暂时繁忙；不启动执行者、线程或定时器。"""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.repository import SchedulerClaimProjectionPending
from agent_py_agent.agent.scheduler.service import SchedulerService, SchedulerWakeClaimResult


def claim_projected_wake(service, signal, *, now):
    # 仅投影尚未提交的明确暂拒可以按原时刻重领原信封；换代、占用和其它拒绝都直接失败。
    for _ in range(5):
        result = service.claim_wake(signal, now=now)
        if (result.status, result.reason_code) != ("busy", "SCHEDULER_STORE_BUSY"):
            break
        assert result.claim is None
        current = service.repository.get_active_run(signal.root_task_id)
        assert current["status"] == "queued" and not current.get("claim_id")
        assert current["wake_signal_id"] == signal.wake_signal_id
        assert service.pending_run_wake(current) is not None
    assert result.status == "claimed" and result.claim is not None, result
    assert result.claim.run_id == signal.root_task_id
    return result.claim


@pytest.mark.parametrize("trigger", ["due", "manual"])
def test_projection_deferral_preserves_wake_and_does_not_spend_an_epoch(trigger):
    signal = SimpleNamespace(wake_signal_id="wake", root_task_id="srun_test", thread_id="thread",
                             reason="scheduled_job_due", metadata={"scheduler_run_id": "srun_test",
                                                                  "scheduler_job_id": "job"})
    row = dict(status="queued", run_id=signal.root_task_id, job_id="job", claim_epoch=0, trigger=trigger,
               thread_id=signal.thread_id, wake_signal_id=signal.wake_signal_id)
    calls, checks = [], []

    def claim_run(run_id, *, lease_seconds, now, wake_signal_id):
        calls.append((run_id, now, wake_signal_id))
        if len(calls) == 1:
            raise SchedulerClaimProjectionPending()
        row.update(status="claimed", claim_epoch=row["claim_epoch"] + 1, claim_id="claim_1")
        return dict(row)

    service = object.__new__(SchedulerService)
    service.repository = SimpleNamespace(get_active_run=lambda key: dict(row) if key == row["run_id"] else None,
                                         event_run_is_current=lambda run: True, claim_run=claim_run,
                                         check_run_claim=lambda *args: checks.append(args))
    link = SimpleNamespace(task_id=signal.root_task_id, thread_id=signal.thread_id, status="active")
    service.conversation_store = SimpleNamespace(
        tasks=SimpleNamespace(transition_guard=lambda key: nullcontext(), load_report=lambda key: (link, None)),
        wakes=SimpleNamespace(pending_one=lambda key: signal if key == signal.wake_signal_id else None))
    service._note_claim_latency = lambda *args, **kwargs: None
    claim = claim_projected_wake(service, signal, now=1000)
    assert calls == [("srun_test", 1000, "wake")] * 2
    assert checks == [("srun_test", "claim_1")] and claim.run["claim_epoch"] == 1


@pytest.mark.parametrize("status", ["stale", "busy"])
def test_other_nonclaims_do_not_get_a_second_attempt(status):
    calls = []

    def claim(signal, *, now):
        calls.append(now)
        return SchedulerWakeClaimResult(status)

    with pytest.raises(AssertionError):
        claim_projected_wake(SimpleNamespace(claim_wake=claim), object(), now=1000)
    assert calls == [1000]
