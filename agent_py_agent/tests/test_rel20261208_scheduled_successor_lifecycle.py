"""rel/20261208 F2 第 2 部分：定时运行的生命周期统一。

定时运行复用终态工作区时会在同一线程派生 ``srun_X-continue-<8hex>[-visit-n]`` 续接链接。
运行收口时原来只关 ``task_id == run_id`` 的根链接，派生链接永远停在 active。这里用真实 SimpleAgent、
真实调度账本和会话存储证明：每个收口点都会把同根、同线程、仍 active 的派生链接按根的状态一起关掉；
其它根、其它线程、多层派生、非 srun_ 身份与已是终态的链接都不动；派生链接写失败不影响根收口。
飞书群线程与 TUI（local/main）线程按同一口径参数化。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler import execution
from agent_py_agent.agent.scheduler.active_run_closeout import (
    SchedulerRunOutcome,
    close_active_run,
    close_failed_run_task,
)
from agent_py_agent.agent.scheduler.service import SchedulerRunClaim
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_scheduler_runtime import _create_job

# 飞书群线程与 TUI 本机线程：收口逻辑不分通道，两条路径同口径跑。
CHANNELS = {
    "feishu": {"channel": "feishu", "channel_conversation_id": "oc_rel_group", "channel_user_id": "ou_rel",
               "canonical_user_id": "ou_rel"},
    "tui": {"channel": "tui", "channel_conversation_id": "local", "channel_user_id": "local",
            "canonical_user_id": "local"},
}
FOREIGN_ROOT = "srun_" + "f" * 32


# LLM: 真实调度账本 reserve/claim 一次运行并绑定根 TaskLink；另建同通道第二线程放跨线程对照链接。
# 函数用途: 为各收口路径准备同一份运行、根链接和两条线程。
def _setup(tmp_path, channel):
    agent = SimpleAgent(AgentConfig(enable_tools=False, memory_path="memory.jsonl"), tmp_path)
    store = agent.conversation_store
    scope = {"owner_id": agent.home_paths.owner_id, "owner_home": str(agent.home_paths.owner_home_dir), "now": 900.0}
    thread = store.threads.get_or_create({**CHANNELS[channel], **scope})
    other = store.threads.get_or_create({**CHANNELS[channel], **scope, "channel_conversation_id": "rel-other"})
    _create_job(agent, thread.thread_id, "rel-lifecycle")
    run = agent.scheduler_repository.reserve_due_runs(now=1_000)[0]
    claimed = agent.scheduler_repository.claim_run(str(run["run_id"]), lease_seconds=300, now=1_001)
    claim = SchedulerRunClaim(run_id=str(run["run_id"]), claim_id=str(claimed["claim_id"]), run=claimed)
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": claim.run_id, "goal": "定时诊断", "now": 1_002})
    return agent, store, thread, other, claim


# LLM: 本根派生两条（含 -visit-n）；对照覆盖其它根、多层派生、非 srun_、其它线程、已终态（移出索引与仍在索引）。
# 函数用途: 绑定一组派生与对照链接，返回本根派生 id 列表和对照 id→初始状态。
def _bind_links(store, thread, other, run_id):
    def bind(thread_id, task_id, status="active"):
        store.tasks.bind({"thread_id": thread_id, "task_id": task_id, "goal": "续接", "now": 1_002})
        if status != "active":
            assert store.tasks.update_status({"task_id": task_id, "status": status, "now": 1_002}) is not None
        return task_id

    own = [bind(thread.thread_id, f"{run_id}-continue-0123abcd"),
           bind(thread.thread_id, f"{run_id}-continue-89abcdef-visit-2")]
    controls = {
        bind(thread.thread_id, f"{FOREIGN_ROOT}-continue-0123abcd"): "active",
        bind(thread.thread_id, f"{run_id}-continue-0123abcd-continue-fedcba98"): "active",
        bind(thread.thread_id, "req_rel-continue-0123abcd"): "active",
        bind(thread.thread_id, "task-plain-rel"): "active",
        bind(other.thread_id, f"{run_id}-continue-22223333"): "active",
        bind(thread.thread_id, f"{run_id}-continue-44445555", "completed"): "completed",
        bind(thread.thread_id, f"{run_id}-continue-66667777", "interrupted"): "interrupted",
    }
    return own, controls


def _status(store, task_id):
    return store.tasks.load(task_id).status


def _assert_closed(store, own, controls, root_id, status):
    assert _status(store, root_id) == status
    assert {task_id: _status(store, task_id) for task_id in own} == dict.fromkeys(own, status)
    assert {task_id: _status(store, task_id) for task_id in controls} == controls


def _wake(store, thread, run_id):
    return store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": run_id,
                                     "reason": "scheduled_job_due", "now": 1_002})


@pytest.mark.parametrize("channel", sorted(CHANNELS))
@pytest.mark.parametrize("ok", [True, False])
def test_finish_target_execution_closes_derived_links_with_root_status(tmp_path, monkeypatch, channel, ok):
    agent, store, thread, other, claim = _setup(tmp_path, channel)
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=1_002)
    own, controls = _bind_links(store, thread, other, claim.run_id)
    signal = _wake(store, thread, claim.run_id)
    monkeypatch.setattr(execution, "_commit_target_result", lambda *_args, **_kwargs: None)
    execution._finish_target_execution(agent, agent.scheduler_service, claim, signal, {}, json.dumps({"ok": ok}),
                                       ok=ok, code="" if ok else "SCHEDULER_EXECUTION_TARGET_FAILED", count=0)
    _assert_closed(store, own, controls, claim.run_id, "completed" if ok else "abandoned")
    assert store.wakes.pending_one(signal.wake_signal_id) is None


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_close_unstarted_task_cancels_derived_links(tmp_path, channel):
    agent, store, thread, other, claim = _setup(tmp_path, channel)
    own, controls = _bind_links(store, thread, other, claim.run_id)
    assert not claim.run.get("started_at")
    execution.close_unstarted_task(agent.scheduler_service, claim.run, now=1_003)
    _assert_closed(store, own, controls, claim.run_id, "cancelled")


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_skipped_target_claim_cancels_derived_links(tmp_path, channel):
    agent, store, thread, other, claim = _setup(tmp_path, channel)
    own, controls = _bind_links(store, thread, other, claim.run_id)
    signal = _wake(store, thread, claim.run_id)
    execution._close_skipped_target_claim(agent.scheduler_service, claim, signal, response="跳过",
                                          error_code="SCHEDULER_EXECUTION_TARGET_UNAVAILABLE")
    _assert_closed(store, own, controls, claim.run_id, "cancelled")


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_failed_run_closes_derived_links_as_failed(tmp_path, channel):
    agent, store, thread, other, claim = _setup(tmp_path, channel)
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=1_002)
    own, controls = _bind_links(store, thread, other, claim.run_id)
    assert agent.scheduler_service.finish(claim, status="failed", error_code="X", error_message="x", now=1_003)
    assert close_failed_run_task(agent.scheduler_service, claim.run, runtime_db=None, now=1_003) is True
    _assert_closed(store, own, controls, claim.run_id, "failed")


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_blocked_run_closes_derived_links_as_blocked(tmp_path, channel):
    agent, store, thread, other, claim = _setup(tmp_path, channel)
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=1_002)
    own, controls = _bind_links(store, thread, other, claim.run_id)
    terminal = close_active_run(agent.scheduler_service, claim, SchedulerRunOutcome(response="本轮停下"), now=1_003)
    assert terminal is not None and terminal["status"] == "failed"
    _assert_closed(store, own, controls, claim.run_id, "blocked")


def test_control_cancel_closes_derived_links_of_cancelled_run(tmp_path):
    from agent_py_agent.agent.scheduler.control import cancel_monitor
    from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case

    agent, _source, _private, job, actor, _scope = local_case(tmp_path)
    repo, store = agent.scheduler_repository, agent.conversation_store
    run = repo.reserve_manual_run(job["job_id"])
    agent.scheduler_service.enqueue_ready_runs(now=run["dispatch_after"])
    signal = next(row for row in store.wakes.pending() if row.root_task_id == run["run_id"])
    assert agent.scheduler_service.claim_wake(signal, now=run["dispatch_after"]).claim is not None
    thread = SimpleNamespace(thread_id=run["thread_id"])
    other = store.threads.get_or_create({**CHANNELS["tui"], "channel_conversation_id": "rel-cancel-other",
                                         "owner_id": agent.home_paths.owner_id,
                                         "owner_home": str(agent.home_paths.owner_home_dir)})
    own, controls = _bind_links(store, thread, other, run["run_id"])
    facts = cancel_monitor(agent, repo, job["job_id"], repo.get_job(job["job_id"])["version"], actor=actor)
    assert facts["cancellation_status"] == "stopped", facts
    _assert_closed(store, own, controls, run["run_id"], "cancelled")


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_derived_link_write_failure_never_breaks_root_closure(tmp_path, monkeypatch, channel):
    agent, store, thread, other, claim = _setup(tmp_path, channel)
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=1_002)
    own, controls = _bind_links(store, thread, other, claim.run_id)
    original = store.tasks.update_status

    def flaky(request):
        if request["task_id"] == own[0]:
            raise OSError("synthetic derived link write failure")
        return original(request)

    monkeypatch.setattr(store.tasks, "update_status", flaky)
    terminal = close_active_run(agent.scheduler_service, claim, SchedulerRunOutcome(response="本轮停下"), now=1_003)
    assert terminal is not None and terminal["status"] == "failed"
    assert _status(store, claim.run_id) == "blocked"
    assert _status(store, own[0]) == "active"
    assert _status(store, own[1]) == "blocked"
    assert {task_id: _status(store, task_id) for task_id in controls} == controls


def test_unreadable_active_index_returns_zero_without_raising(tmp_path, monkeypatch):
    agent, store, thread, other, claim = _setup(tmp_path, "tui")
    own, _controls = _bind_links(store, thread, other, claim.run_id)

    def broken(_thread_id):
        raise OSError("synthetic active index failure")

    monkeypatch.setattr(store.tasks, "active_report", broken)
    assert execution.close_scheduled_successor_links(store, run_id=claim.run_id, thread_id=thread.thread_id,
                                                     status="cancelled") == 0
    execution.close_unstarted_task(agent.scheduler_service, claim.run, now=1_003)
    assert _status(store, claim.run_id) == "cancelled"
    assert all(_status(store, task_id) == "active" for task_id in own)


# 生产上残留 60 条 -continue- 链接；这里按 2 倍放大，在同一线程的活动索引里混入 120 条其它根的派生链接。
@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_closure_selects_only_own_derived_links_among_amplified_foreign_links(tmp_path, channel):
    agent, store, thread, other, claim = _setup(tmp_path, channel)
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=1_002)
    own, controls = _bind_links(store, thread, other, claim.run_id)
    foreign = []
    for index in range(120):
        task_id = f"srun_{index:032x}-continue-{index:08x}" + ("-visit-2" if index % 3 == 0 else "")
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "残留", "now": 1_002})
        foreign.append(task_id)
    terminal = close_active_run(agent.scheduler_service, claim, SchedulerRunOutcome(response="本轮停下"), now=1_003)
    assert terminal is not None and terminal["status"] == "failed"
    _assert_closed(store, own, controls, claim.run_id, "blocked")
    assert all(_status(store, task_id) == "active" for task_id in foreign)
    links, errors = store.tasks.active_report(thread.thread_id)
    assert not errors and {link.task_id for link in links} >= set(foreign)


# ---- 迟到唤醒：定时运行已确定结束而链接仍 active（派生续接残留，或强杀/恢复后的根）----

LATE_REASON = "subagent_runner_finished"
LINK_STATUS_FOR_RUN = {"done": "completed", "failed": "failed", "cancelled": "cancelled", "skipped": "cancelled"}


# LLM: 真实调度账本把运行推进到指定状态；根链接与一条派生链接都保持 active，模拟收口遗漏或强杀后的残留。
# 函数用途: 准备"运行状态已定、链接仍 active"的现场，返回 agent、存储、线程、claim 与派生 id。
def _run_in_state(tmp_path, channel, status):
    agent, store, thread, _other, claim = _setup(tmp_path, channel)
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=1_002)
    derived = f"{claim.run_id}-continue-0123abcd"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": derived, "goal": "续接", "now": 1_002})
    if status == "waiting":
        assert agent.scheduler_service.park_waiting(claim, now=1_003)
    elif status != "running":
        assert agent.scheduler_service.finish(claim, status=status, error_code="" if status == "done" else "X",
                                              error_message="" if status == "done" else "x", now=1_003)
    assert agent.scheduler_repository.effect_run(claim.run_id)["status"] == status
    return agent, store, thread, claim, derived


# LLM: 原 BackgroundMainAgentScheduler 与 runtime；run_once 只记录，任何模型回合都会留下调用记录。
# 函数用途: 构造真实后台调度器并返回回合调用记录。
def _scheduler(agent):
    from agent_py_agent.agent.conversation import runtime

    executor = runtime.BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store)
    calls = []
    executor.run_once = lambda request: calls.append(request) or SimpleNamespace()
    return runtime.BackgroundMainAgentScheduler({"runtime": executor, "store": agent.conversation_store}), calls


def _skip(scheduler, signal, handled):
    from agent_py_agent.agent.conversation import runtime

    return runtime._skip_pending_wake_signal(scheduler, signal, current=2_000.0, reported=set(),
                                             handled=handled, attempted=set())


def _late_wake(store, thread, root, *, reason=LATE_REASON, metadata=None):
    request = {"thread_id": thread.thread_id, "root_task_id": root, "reason": reason, "now": 1_500}
    if metadata is not None:
        request["metadata"] = metadata
    return store.wakes.raise_signal(request)


@pytest.mark.parametrize("channel", sorted(CHANNELS))
@pytest.mark.parametrize("kind", ["root", "derived"])
@pytest.mark.parametrize("status", sorted(LINK_STATUS_FOR_RUN))
def test_late_wake_of_ended_scheduled_run_is_consumed_and_stale_link_closed(tmp_path, channel, kind, status):
    agent, store, thread, claim, derived = _run_in_state(tmp_path, channel, status)
    root = claim.run_id if kind == "root" else derived
    scheduler, calls = _scheduler(agent)
    signal = _late_wake(store, thread, root)
    handled = set()
    assert _skip(scheduler, signal, handled) is True
    assert signal.wake_signal_id in handled and store.wakes.pending_one(signal.wake_signal_id) is None
    assert calls == []
    assert _status(store, root) == LINK_STATUS_FOR_RUN[status]
    untouched = derived if kind == "root" else claim.run_id
    assert _status(store, untouched) == "active"
    # 链接已收口后，下一条迟到唤醒直接走原"非 active 根"分支。
    again = _late_wake(store, thread, root)
    assert _skip(scheduler, again, set()) is True and store.wakes.pending_one(again.wake_signal_id) is None


@pytest.mark.parametrize("channel", sorted(CHANNELS))
@pytest.mark.parametrize("state", ["running", "waiting", "unknown", "lookup_error", "no_repository", "other_thread"])
def test_late_wake_keeps_original_behaviour_when_run_not_definitively_ended(tmp_path, monkeypatch, channel, state):
    status = {"running": "running", "waiting": "waiting", "unknown": "unknown"}.get(state, "done")
    agent, store, thread, claim, derived = _run_in_state(tmp_path, channel, status)
    if state == "lookup_error":
        def broken(_run_id):
            raise OSError("synthetic scheduler lookup failure")
        monkeypatch.setattr(agent.scheduler_repository, "effect_run", broken)
    elif state == "no_repository":
        monkeypatch.setattr(agent, "scheduler_repository", None)
    elif state == "other_thread":
        real = agent.scheduler_repository.effect_run
        monkeypatch.setattr(agent.scheduler_repository, "effect_run",
                            lambda run_id: {**real(run_id), "thread_id": "thread-elsewhere"})
    scheduler, calls = _scheduler(agent)
    for root in (claim.run_id, derived):
        signal = _late_wake(store, thread, root)
        handled = set()
        _skip(scheduler, signal, handled)
        assert signal.wake_signal_id not in handled
        assert store.wakes.pending_one(signal.wake_signal_id) is not None
        assert _status(store, root) == "active"
    assert calls == []


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_scheduler_and_cached_owner_delivery_wakes_still_survive_ended_run(tmp_path, channel):
    agent, store, thread, claim, derived = _run_in_state(tmp_path, channel, "done")
    scheduler, _calls = _scheduler(agent)
    due = _late_wake(store, thread, claim.run_id, reason="scheduled_job_due")
    cached = _late_wake(store, thread, derived, metadata={"owner_delivery": {
        "schema_version": "wake-owner-delivery.v1", "reason": LATE_REASON, "task_id": derived, "content": "已冻结的结果"}})
    for signal, root in ((due, claim.run_id), (cached, derived)):
        handled = set()
        assert _skip(scheduler, signal, handled) is False
        assert signal.wake_signal_id not in handled
        assert store.wakes.pending_one(signal.wake_signal_id) is not None
        assert _status(store, root) == "active"
