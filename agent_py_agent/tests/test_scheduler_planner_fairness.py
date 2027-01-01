"""只用假时钟和合成持久信号验证规划轮转与干净回合边界。"""
from collections import OrderedDict
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.local_storage import owner_read_index
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_conveyor_m19_segment_yield import _supervisor_with_ready_owners


def _signal(key):
    return WakeSignal(wake_signal_id=key, thread_id=f"t-{key}", root_task_id=key,
                      reason="scheduled_job_due", dedupe_key=f"scheduler-run:{key}",
                      metadata={"scheduler_run_id": key, "scheduler_job_id": "job"})


def test_backoff_owners_do_not_spend_the_only_planning_slot(tmp_path, monkeypatch):
    # 上一批无关根的写提示填满提示页时，规划器必须续拍；本例只提交下面这一条活动。
    monkeypatch.setattr(owner_read_index, "_SCHEDULE_CHANGES", OrderedDict())
    supervisor, clock, events = _supervisor_with_ready_owners(monkeypatch, slots=1, owners=40)
    del supervisor._owner_plan_backoff_state, supervisor._note_owner_plan
    supervisor._base_agent.config.background_idle_owner_max_backoff_seconds = 10
    supervisor._registry = ActiveOwnerRegistry(max_owners=40)

    def sleep(key, scheduler):
        signature = supervisor._owner_plan_backoff_state(key, scheduler, active=False)[2]
        supervisor._note_owner_plan(key, signature, 10., clock[0])

    for key, scheduler in {"base": supervisor._base_scheduler, **supervisor._owner_schedulers}.items():
        config = NS(my_agent_owner_provider="local", my_agent_owner_kind="user", my_agent_owner_id=key)
        scheduler.runtime.agent = NS(config=config)
        scheduler.store = NS(wake_queue_dir=tmp_path / key)
        sleep(key, scheduler)
    supervisor._registry.record(OwnerIdentity.local_user("owner-39"))
    supervisor._submit_ready_thread_ticks()
    print("one slot, 39 backed off: first pass", events, supervisor._thread_submit_counts)
    assert events == [("plan", "owner-39"), ("submit", "owner-39")]
    assert supervisor._thread_submit_counts == (1, 1)
    supervisor._inflight.clear()
    sleep("owner-39", supervisor._owner_schedulers["owner-39"])
    # 模拟上一次真实空规划的收尾：退避记录和就绪堆必须一起更新。
    supervisor._project_owner_readiness(supervisor._planner_ready, "owner-39", clock[0])
    supervisor._submit_ready_thread_ticks()
    assert supervisor._thread_submit_counts == (0, 0)
    assert not supervisor._thread_plan_remaining


def _scheduler(monkeypatch, events, hints):
    monkeypatch.setattr(runtime, "time", NS(monotonic=lambda: 50.))
    monkeypatch.setattr(runtime, "_wake_waits_this_tick", lambda *a: False)

    def page(**kwargs):
        events.append("page")
        return [_signal("normal")]

    def one(wake_id, **kwargs):
        events.append(wake_id)
        return None if wake_id == "gone" else _signal(wake_id)

    scheduler = object.__new__(runtime.BackgroundMainAgentScheduler)
    scheduler.store = NS(wakes=NS(planning_pending_cursor=lambda: NS(page=page, done=False), pending_one=one))
    scheduler._gateway_scheduler_wake_ids = hints
    scheduler._supply_backoff = NS(should_attempt=lambda key, now, **_kw: key != "t-cooling")
    scheduler._recovery_guard = NS(block_for_task=lambda key: None)
    return scheduler


def test_overrun_still_reads_hint_before_constructing_page(monkeypatch):
    events = []
    scheduler = _scheduler(monkeypatch, events, ("due",))
    ready = scheduler.ready_thread_ids(now=1000, limit=1, deadline=49.)
    print("expired prepare: ready", ready, "reads", events)
    assert ready == ("t-due",) and events == ["due"]


def test_hint_is_lazy_retains_unread_ids_and_cannot_bypass_retry(monkeypatch):
    events = []
    scheduler = _scheduler(monkeypatch, events, ("gone", "cooling", "due", "second"))
    ready = scheduler.ready_thread_ids(now=1000, limit=1, deadline=51.)
    assert ready == ("t-due",) and events == ["gone", "cooling", "due"]
    assert "second" in scheduler._gateway_scheduler_wake_ids
    turns = [scheduler.ready_thread_ids(now=1000, limit=1, deadline=51.) for _ in range(2)]
    assert set(turns) == {("t-normal",), ("t-second",)}


def test_hint_slot_is_not_spent_again_by_directory_cursor(monkeypatch):
    events = []
    scheduler = _scheduler(monkeypatch, events, ("due",))

    def page(*, limit, deadline):
        events.append(limit)
        return [_signal("normal")]

    scheduler.store.wakes.planning_pending_cursor = lambda: NS(page=page, done=False)
    assert scheduler.ready_thread_ids(now=1000, limit=2, deadline=51.) == ("t-due", "t-normal")
    assert events == ["due", 1]


def test_overdue_wakes_age_only_between_clean_turns(monkeypatch):
    signal = _signal("due")
    run = dict(status="queued", job_id="job", thread_id=signal.thread_id, wake_signal_id="due",
               scheduled_for=1000., dispatch_after=1002., trigger="due")
    facts = [{}, None]
    claims = NS(load_report=lambda thread: tuple(facts), foreground_blocks_background=lambda *a, **kw: False)
    service = NS(repository=NS(get_active_run=lambda *a, **kw: run, owner={"id": "u"}),
                 slow_transition_seconds=lambda: 5., monitor_jitter_window_seconds=30)
    scheduler = NS(runtime=NS(agent=NS()), store=NS(claims=claims), scheduler_service=service)
    monkeypatch.setattr(runtime, "user_input_turn_on_lane", lambda *a, **kw: True)
    monkeypatch.setattr(runtime, "_background_claim_scope_id", lambda *a: "")

    def waits(now=1008):
        return runtime._scheduled_wake_waits_for_user_turn(scheduler, signal, now)

    assert waits(1005)
    assert not waits(1006)  # 实际预留慢两秒，不推迟老化边界。
    from agent_py_agent.agent.scheduler import schedule

    monkeypatch.setattr(schedule, "monitor_jitter_seconds", lambda *args, **kwargs: 2)
    run["execution_target"] = {"kind": "script"}
    assert waits(1007)  # 计划错峰才应扣除。
    for state in ({"status": "running"}, {"status": "running", "recover_same_task_only": True}, {"status": "unknown"}):
        facts[0] = state
        assert waits()
    facts[:] = [{}, {"error": "uncertain"}]
    assert waits()
    facts[:] = [{}, None]
    assert not waits()
    facts[0] = {"status": "finished"}
    assert not waits()
    run["trigger"] = "manual"
    assert waits()
    run["queue_deadline_at"] = 1008.
    assert not waits()


@pytest.mark.parametrize("owner", ("tui-local-main", "feishu-user"))
def test_actual_queued_turn_can_age_but_pinned_claim_still_wins(tmp_path, owner):
    import json
    from dataclasses import asdict

    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id
    from agent_py_agent.tests.test_scheduler_pickup_lag import (
        _background_scheduler,
        _foreground,
        _interval,
    )
    from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import _case, _job_runs

    agent, repo, job = _case(tmp_path, owner)
    job = _interval(repo, job, 600, 300)
    scheduler = _background_scheduler(agent)
    service = agent.scheduler_service
    service.enqueue_ready_runs(now=1000.)
    (run,) = _job_runs(repo, job["job_id"])
    thread = run["thread_id"]
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    request = paths.inbox / "opening.json"
    request.write_text(json.dumps({
        "id": request.stem, "prompt": "继续", "conversation": {"thread_id": thread},
        REQUEST_OWNER_KEY: asdict(owner_identity_from_owner_id(agent.home_paths.owner_id)),
    }), encoding="utf-8")
    assert claim_request(paths, request) is not None
    threshold = 1000. + service.slow_transition_seconds()
    assert thread not in scheduler.ready_thread_ids(now=threshold)
    with _foreground(scheduler.store, thread) as holder:
        assert thread not in scheduler.ready_thread_ids(now=threshold + 1.)
    assert thread not in scheduler.ready_thread_ids(now=threshold + 2.)
    assert scheduler.store.claims.finish({"thread_id": thread, "claim_id": holder["claim_id"], "status": "finished"})
    assert thread in scheduler.ready_thread_ids(now=threshold + 3.)
    pending = repo.get_active_run(run["run_id"])
    assert pending["claim_epoch"] == 0 and pending["wake_signal_id"] == run["wake_signal_id"]
