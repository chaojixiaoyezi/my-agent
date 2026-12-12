"""已知的调度唤醒不必等目录重新扫到，模型看到的等待原因也沿用原账。"""
import time

import pytest

from agent_py_agent.tests.test_scheduler_pickup_lag import _background_scheduler, _foreground, _interval
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case, _job_runs


@pytest.mark.parametrize("owner", OWNERS)
def test_idle_wake_before_directory_wrap(tmp_path, owner, monkeypatch):
    agent, repo, job = _case(tmp_path, owner)
    agent.config.enable_tools = False
    agent.backend = _Backend()
    agent.delivery_service = _RetryDelivery()
    agent.delivery_service.status = "sent"
    scheduler = _background_scheduler(agent)
    store = agent.conversation_store
    thread = job["thread_id"]
    job = _interval(repo, job, 60, 60)
    assert job["execution"]["mode"] == "followup"
    # 老版留下的伴生文件占用枚举页，但不构成可执行任务。正常轮次在 normal 目录。
    urgent = store.storage.wake_queue_dir / "urgent"
    urgent.mkdir(parents=True, exist_ok=True)

    def old_sidecars():
        for index in range(2048):
            (urgent / f"wake-{index:016x}.json.lock").touch()

    old_sidecars()
    wall = job["next_run_at"]
    monkeypatch.setattr(time, "time", lambda: wall)

    def visit():
        deadline = time.monotonic() + 1
        scheduler._enqueue_scheduler_runs(now=wall, deadline=deadline)
        future = getattr(getattr(agent.scheduler_service, "round_supervision", None), "future", None)
        if future is not None:
            future.result(timeout=10)
        return scheduler.ready_thread_ids(now=wall, limit=1, deadline=deadline)

    try:
        for _ in range(105):
            if thread in visit():
                break
            wall += 1
        (run,) = _job_runs(repo, job["job_id"])
        wake = store.wakes.pending_one(run["wake_signal_id"])
        assert wake.root_task_id == run["run_id"] and run["claim_epoch"] == 0
        assert wall - run["scheduled_for"] < 5
        idle_start = wall
        scheduler.tick_thread(thread, now=wall)
        assert store.wakes.pending_one(wake.wake_signal_id) is None
        first_id = run["run_id"]
        # 再次构造已迁移主文件遗留的旧伴生项。第一轮工作片已清理旧目录。
        old_sidecars()
        wall = job["next_run_at"] + 60
        for _ in range(5):
            if thread in visit():
                break
            wall += 1
        else:
            pytest.fail("第二轮唤醒未及时进入规划")
        (run,) = _job_runs(repo, job["job_id"])
        wake = store.wakes.pending_one(run["wake_signal_id"])
        # 规划和工作片之间才抵达的前台也不能被越过。后续靠已发布信号的复核接力。
        with _foreground(store, thread) as holder:
            assert scheduler.tick_thread(thread, now=wall) == []
            assert thread not in visit()
            assert repo.get_active_run(run["run_id"])["claim_epoch"] == 0
        assert store.claims.finish({"thread_id": thread, "claim_id": holder["claim_id"], "status": "finished"})
        for _ in range(4):
            wall += 1
            if thread in visit():
                break
        else:
            pytest.fail("已发布的原唤醒未在车道释放后被发现")
        scheduler.tick_thread(thread, now=wall)
        rows, errors = repo.history(job_id=job["job_id"])
        assert not errors and [(r["run_id"], r["status"], r["claim_epoch"], r["started_at"]) for r in rows] == [
            (run["run_id"], "done", 1, wall), (first_id, "done", 1, idle_start)]
        assert len(agent.backend.prompts) == 2 and store.wakes.pending_one(wake.wake_signal_id) is None
    finally:
        scheduler.close_gateway_ready_planning()
