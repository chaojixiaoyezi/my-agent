"""同会话的调度唤醒在前台退出和后台规划分片交界处仍能取得执行权。"""
import pytest

from agent_py_agent.tests.test_scheduler_pickup_lag import _background_scheduler, _foreground
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case


@pytest.mark.parametrize("owner", OWNERS)
def test_manual_wake_waits_for_creating_turn_before_leasing(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    agent.config.enable_tools = False
    agent.backend = _Backend()
    agent.delivery_service = _RetryDelivery()
    agent.delivery_service.status = "sent"
    store = agent.conversation_store
    scheduler = _background_scheduler(agent)
    thread = job["thread_id"]
    with _foreground(store, thread) as holder:
        run = repo.reserve_manual_run(job["job_id"], now=1000)
        now = run["dispatch_after"]
        agent.scheduler_service.enqueue_ready_runs(now=now)
        pending = repo.get_active_run(run["run_id"])
        wake_id = pending["wake_signal_id"]
        assert wake_id and pending["thread_id"] == thread and pending["trigger"] == "manual"

        ready = thread in scheduler.ready_thread_ids(now=now)
        epochs = []
        # 规划前已提交的工作片也必须在消费时重新让行。
        for step in range(4):
            assert scheduler.tick_thread(thread, now=now + step * 8) == []
            pending = repo.get_active_run(run["run_id"])
            assert pending["status"] == "queued" and not pending["started_at"]
            epochs.append(pending["claim_epoch"])
        assert (ready, epochs) == (False, [0] * 4)
    # 进程内登记结束，已钉住的持久租约仍需前台请求按原身份释放。
    assert thread not in scheduler.ready_thread_ids(now=now + 25)
    assert store.wakes.pending_one(wake_id).root_task_id == run["run_id"]
    assert store.claims.finish({"thread_id": thread, "claim_id": holder["claim_id"],
                                "status": "finished", "now": now + 25})
    assert thread in scheduler.ready_thread_ids(now=now + 26)
    scheduler.tick_thread(thread, now=now + 26)
    history, errors = repo.history(job_id=job["job_id"])
    assert not errors
    assert [(r["run_id"], r["status"], r["claim_epoch"]) for r in history] == [(run["run_id"], "done", 1)]
    assert store.wakes.pending_one(wake_id) is None and len(agent.backend.prompts) == 1
