"""同会话的调度唤醒在前台退出和后台规划分片交界处仍能取得执行权。"""
import pytest

from agent_py_agent.tests.test_scheduler_pickup_lag import _background_scheduler, _foreground
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case, _lane


@pytest.mark.parametrize("owner", OWNERS)
def test_manual_wake_waits_for_creating_turn_before_leasing(tmp_path, owner):
    agent, repo, job = _case(tmp_path, owner)
    agent.config.enable_tools = False
    agent.backend = _Backend()
    agent.delivery_service = _RetryDelivery()
    agent.delivery_service.status = "sent"
    store = agent.conversation_store
    scheduler = _background_scheduler(agent)
    thread = _lane(agent, job)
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


@pytest.mark.parametrize("owner", OWNERS)
def test_second_wake_outlives_exhausted_gateway_prepare_slices(tmp_path, owner, monkeypatch):
    import time
    from types import SimpleNamespace

    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.backends.base import EchoBackend
    from agent_py_agent.agent.conversation import process_events, runtime, store_wakes
    from agent_py_agent.cli import gateway_loops as loops
    from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry

    agent, repo, job = _case(tmp_path, owner)
    backend = _Backend()
    agent.backend = EchoBackend()
    agent.backend.generate = backend.generate
    agent.delivery_service = _RetryDelivery()
    agent.delivery_service.status = "sent"
    scheduler = _background_scheduler(agent)
    store = agent.conversation_store
    wall = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: wall)
    ScriptStore(agent.home_paths.owner_home_dir).save_script(
        AssetDescriptor(id="check", kind="script", name="巡检", owner_id=agent.home_paths.owner_id),
        'import os, pathlib\np = pathlib.Path(os.environ["MY_AGENT_SCRIPT_DATA_DIR"]) / "seen"\n'
        'if p.exists(): print("发现变更")\np.touch()\n',
    )
    job = repo.update_job(job["job_id"], expected_version=job["version"], now=wall - 1, patch={
        "schedule": {"kind": "every", "every_seconds": 60, "anchor_at": wall, "timezone": "UTC"},
        "pre_script": "check", "misfire_grace_seconds": 60,
    })
    thread = _lane(agent, job)
    agent.scheduler_service.enqueue_ready_runs(now=wall)
    scheduler.tick_thread(thread, now=wall)
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors and [(r["status"], r["delivery_reason"]) for r in rows] == [("done", "pre_script_quiet")]
    assert not backend.prompts

    wall += 60
    agent.scheduler_service.enqueue_ready_runs(now=wall)
    (signal,) = [w for w in store.wakes.pending() if w.thread_id == thread]
    assert signal.root_task_id != rows[0]["run_id"]
    assert thread in scheduler.ready_thread_ids(now=wall)
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = agent
    supervisor._lane_retry = BackgroundLaneRetry()
    mono = time.monotonic()
    clock = SimpleNamespace(monotonic=lambda: mono, time=lambda: wall)
    budget = loops._THREAD_PLAN_STAGE_BUDGET_SECONDS

    def completions(*args, **kwargs):
        nonlocal mono
        mono += 1.47

    def learning(**kwargs):
        nonlocal mono
        mono += budget - .001

    def after_prepare(scheduler):
        nonlocal mono
        mono += .002

    # 一个慢步骤跨拍，余下步骤在窗口末端完成，切换到就绪读取时仅剩的 1ms 也已用完。
    with monkeypatch.context() as patch:
        for module in (runtime, store_wakes, loops):
            patch.setattr(module, "time", clock)
        patch.setattr(process_events, "reconcile_process_completions", completions)
        patch.setattr(scheduler, "_repair_completed_task_learning_wakes", learning)
        patch.setattr(loops, "_log_slow_prepare_operations", after_prepare)
        try:
            for visit in range(40):
                ready = supervisor._plan_owner_threads(
                    owner, scheduler, 1, active_threads=set(), active_agents=set(),
                    planned_at=wall, planned_mono=mono, deadline=mono + budget,
                )
                if thread in ready:
                    break
                mono += 8
                wall += 8
        finally:
            supervisor._drop_owner_planner_scope(owner)
            scheduler.close_gateway_ready_planning()
    pending = repo.get_active_run(signal.root_task_id)
    assert pending["wake_signal_id"] == signal.wake_signal_id
    assert pending["claim_epoch"] == 0 and not pending["started_at"]
    assert ready == [thread] and visit * 8 < 60
    scheduler.tick_thread(thread, now=wall)
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors and len(rows) == 2
    assert [(r["status"], r["claim_epoch"]) for r in rows if r["run_id"] == signal.root_task_id] == [("done", 1)]
    assert store.wakes.pending_one(signal.wake_signal_id) is None and len(backend.prompts) == 1
    assert "发现变更" in backend.prompts[0]


@pytest.mark.parametrize("owner", OWNERS)
def test_partial_prepare_stays_active_and_expired_wake_settles(tmp_path, owner, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation import process_events, runtime

    agent, repo, job = _case(tmp_path, owner)
    job = repo.update_job(job["job_id"], expected_version=job["version"], now=900,
                          patch={"policy": {"queue_timeout_seconds": 20}})
    scheduler = _background_scheduler(agent)
    store, thread = agent.conversation_store, _lane(agent, job)
    with _foreground(store, thread) as holder:
        run = repo.reserve_manual_run(job["job_id"], now=1000)
        (wake_id,) = agent.scheduler_service.enqueue_ready_runs(now=run["dispatch_after"])
        mono = 0.0

        def completions(*args, **kwargs):
            nonlocal mono
            mono += .2

        with monkeypatch.context() as patch:
            patch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: mono))
            patch.setattr(process_events, "reconcile_process_completions", completions)
            scheduler.prepare_tick(now=1019, include_orphan_supervision=False, deadline=.175)
        assert scheduler.gateway_ready_planning_incomplete()
        assert thread not in scheduler.ready_thread_ids(now=1019)
        assert thread in scheduler.ready_thread_ids(now=1020)
        assert not scheduler.tick_thread(thread, now=1020)
        assert store.wakes.pending_one(wake_id) is None
        assert store.claims.load(thread)["claim_id"] == holder["claim_id"]
    assert store.claims.finish({"thread_id": thread, "claim_id": holder["claim_id"], "status": "finished"})
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors
    assert [(r["status"], r["error_code"], r["started_at"]) for r in rows] == [
        ("skipped", "SCHEDULER_QUEUE_EXPIRED", 0)]
