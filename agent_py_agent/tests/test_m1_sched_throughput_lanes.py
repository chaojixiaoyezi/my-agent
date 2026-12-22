"""M1 调度吞吐：各 owner 的调度拍在后台池里并行推进，规划线程不等预热、不串行承担账本写。"""
import concurrent.futures
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickProgress
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_conveyor_m19_segment_yield import _supervisor_with_ready_owners
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case

FEISHU = "providers/feishu/users/ou_m1_lane"
MAIN = "local/main"


def test_progress_continues_only_mid_pass_or_on_ready_cursors(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("agent_py_agent.agent.scheduler.dispatch.time", NS(monotonic=lambda: clock[0]))
    progress = SchedulerTickProgress()
    assert not progress.continuable()
    progress.phase = 3  # 本轮被片预算截在中途
    assert progress.continuable()
    progress.phase = 0
    progress.after["due"] = object()  # 预留分页未完，且该阶段没有退避
    assert progress.continuable()
    progress._phase_waits["due"] = (clock[0] + 5.0, 5.0)  # 锁忙退避中：留给下一次访问，不空转
    assert not progress.continuable() and progress.pending()
    clock[0] += 5.0
    assert progress.continuable()


def _scheduler_with_slices(monkeypatch, plan, *, waits=()):
    """plan: 每片返回的唤醒编号与片后是否仍可续做。"""
    scheduler = object.__new__(runtime.BackgroundMainAgentScheduler)
    slices = iter(plan)
    state = {"continuable": False, "calls": 0}

    def tick_slice(*, now, deadline, direct_history=False):
        assert direct_history  # 车道不碰规划线程独占的 Gateway 历史修复状态
        state["calls"] += 1
        wake_ids, state["continuable"] = next(slices)
        return wake_ids

    scheduler._scheduler_tick_slice = tick_slice
    scheduler.scheduler_service = NS(tick_slice_continuable=lambda: state["continuable"])
    ready = iter(waits)
    scheduler._scheduler_storage_wait = NS(ready=lambda _now: next(ready, True))
    return scheduler, state


def test_lane_runs_stages_back_to_back_without_waiting_for_the_next_visit(monkeypatch):
    # 预留、准入、准备/挂接三片在同一车道内连续推进；第三片完成整轮后交回规划线程。
    scheduler, state = _scheduler_with_slices(monkeypatch, [([], True), ([], True), (["w1"], False), (["never"], False)])
    wake_ids = scheduler.advance_scheduler_runs(deadline=time.monotonic() + 30)
    assert wake_ids == ["w1"] and state["calls"] == 3


def test_lane_is_bounded_by_slice_count_storage_wait_and_stop(monkeypatch):
    endless = [([f"w{i}"], True) for i in range(64)]
    scheduler, state = _scheduler_with_slices(monkeypatch, endless)
    assert len(scheduler.advance_scheduler_runs(deadline=time.monotonic() + 30)) == runtime.SCHEDULER_LANE_SLICE_COUNT
    scheduler, state = _scheduler_with_slices(monkeypatch, endless, waits=[False])
    assert scheduler.advance_scheduler_runs(deadline=time.monotonic() + 30) == ["w0"] and state["calls"] == 1
    scheduler, state = _scheduler_with_slices(monkeypatch, endless)
    assert scheduler.advance_scheduler_runs(deadline=time.monotonic() + 30, stopping=lambda: True) == []
    scheduler, state = _scheduler_with_slices(monkeypatch, endless)
    assert scheduler.advance_scheduler_runs(deadline=time.monotonic() - 1) == ["w0"] and state["calls"] == 1


def test_prepare_step_delegates_to_the_gateway_lane_and_falls_back_inline():
    scheduler = object.__new__(runtime.BackgroundMainAgentScheduler)
    inline = []
    scheduler._scheduler_tick_slice = lambda *, now, deadline=None: inline.append((now, deadline)) or ["inline"]
    submitted = []
    scheduler._gateway_submit_scheduler_lane = lambda current, now: submitted.append(now) or True
    scheduler._advance_scheduler_runs_step(now=10.0, deadline=99.0)
    assert submitted == [10.0] and inline == [] and not getattr(scheduler, "_gateway_scheduler_wake_ids", ())
    # 全局工位满：本拍按原分片同步推进，不让到期工作饿死。
    scheduler._gateway_submit_scheduler_lane = lambda current, now: False
    scheduler._advance_scheduler_runs_step(now=11.0, deadline=99.0)
    assert inline == [(11.0, 99.0)] and scheduler._gateway_scheduler_wake_ids == ("inline",)
    # 直接调度器（无期限）始终同步全量推进。
    scheduler._gateway_submit_scheduler_lane = lambda current, now: True
    scheduler._advance_scheduler_runs_step(now=12.0)
    assert inline[-1] == (12.0, None)


class _LaneScheduler:
    """一个 owner 的调度器替身：车道片阻塞到放行，证明多个 owner 同时在途。"""

    def __init__(self, owner_id, *, idle=False, entered=None, release=None):
        self.runtime = NS(agent=NS(owner_id=owner_id, subagents=None))
        self.hints = ()
        self.entered, self.release = entered, release
        self.continuable = False
        self.scheduler_service = NS(tick_slice_idle=lambda *, now: idle,
                                    tick_slice_continuable=lambda: self.continuable)

    def advance_scheduler_runs(self, *, deadline, stopping):
        if self.entered is not None:
            self.entered.release()
            assert self.release.wait(10)
        return [f"wake-{self.runtime.agent.owner_id}"]

    def _note_gateway_scheduler_wake_ids(self, wake_ids):
        self.hints = (*self.hints, *wake_ids)


def _lane_supervisor(slots=8):
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = NS(config=NS(background_owner_workers=slots))
    supervisor._inflight = OrderedDict()
    supervisor._executor = ThreadPoolExecutor(max_workers=slots, thread_name_prefix="bg-owner")
    supervisor._shutdown_control = BackgroundShutdown()
    supervisor._shutdown_control.bind(supervisor)
    return supervisor


def test_feishu_and_main_owner_lanes_run_in_parallel_once_each_and_report_back():
    entered, release = threading.Semaphore(0), threading.Event()
    supervisor = _lane_supervisor()
    main = _LaneScheduler(MAIN, entered=entered, release=release)
    feishu = _LaneScheduler(FEISHU, entered=entered, release=release)
    supervisor._base_scheduler = main
    try:
        assert supervisor._submit_scheduler_lane(main, 1000.0)
        assert supervisor._submit_scheduler_lane(feishu, 1000.0)
        # 两个 owner 的调度片同时在途：规划线程不再串行承担它们的账本写。
        assert entered.acquire(timeout=10) and entered.acquire(timeout=10)
        main_lane = (loops._BASE_SCHEDULER_KEY, loops._SCHEDULER_LANE_ID)
        feishu_lane = (id(feishu.runtime.agent), loops._SCHEDULER_LANE_ID)
        assert list(supervisor._inflight) == [main_lane, feishu_lane]
        # 在途键即身份检查：同一 owner 不会再提交第二条，也不回落同步执行。
        assert supervisor._submit_scheduler_lane(main, 1001.0) and supervisor._submit_scheduler_lane(feishu, 1001.0)
        assert len(supervisor._inflight) == 2
        assert supervisor._retire_lane_counts == {id(main.runtime.agent): 1, id(feishu.runtime.agent): 1}
        release.set()
        deadline = time.monotonic() + 10
        while not all(future.done() for future in supervisor._inflight.values()):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert supervisor._collect_finished_ticks() == []
        assert not supervisor._inflight and supervisor._retire_lane_counts == {}
        assert main.hints == (f"wake-{MAIN}",) and feishu.hints == (f"wake-{FEISHU}",)
        assert list(supervisor._urgent_schedulers) == [loops._BASE_SCHEDULER_KEY, id(feishu.runtime.agent)]
        assert supervisor._shutdown_control.blockers() == []
    finally:
        release.set()
        supervisor._executor.shutdown(wait=True)


def test_idle_owner_last_free_slot_and_stopping_do_not_submit_lanes():
    supervisor = _lane_supervisor(slots=2)
    try:
        for owner_id in (MAIN, FEISHU):
            idle = _LaneScheduler(owner_id, idle=True)
            supervisor._base_scheduler = idle if owner_id == MAIN else None
            assert supervisor._submit_scheduler_lane(idle, 1000.0) and not supervisor._inflight
        supervisor._inflight[("other", "thread-x")] = Future()  # 一个工位被会话车道占用，只剩最后一个
        busy = _LaneScheduler(FEISHU)
        # 最后一个空工位留给就绪会话：调度拍由规划拍按原分片同步推进，两边都不饿死。
        assert supervisor._submit_scheduler_lane(busy, 1000.0) is False
        supervisor._inflight.clear()
        supervisor._shutdown_control.stopping = True
        assert supervisor._submit_scheduler_lane(busy, 1000.0) and not supervisor._inflight
    finally:
        supervisor._executor.shutdown(wait=True)


def test_lane_without_new_wakes_does_not_promote_the_owner():
    supervisor = _lane_supervisor()
    quiet = _LaneScheduler(FEISHU)
    quiet.advance_scheduler_runs = lambda **_kw: []
    supervisor._base_scheduler = None
    try:
        assert supervisor._submit_scheduler_lane(quiet, 1000.0)
        next(iter(supervisor._inflight.values())).result(timeout=10)
        supervisor._collect_finished_ticks()
        assert not getattr(supervisor, "_urgent_schedulers", {}) and quiet.hints == ()
        quiet.continuable = True  # 车道期限用尽仍有可续分片：排进活动队列由下一拍续提交
        assert supervisor._submit_scheduler_lane(quiet, 1001.0)
        next(iter(supervisor._inflight.values())).result(timeout=10)
        supervisor._collect_finished_ticks()
        assert list(supervisor._urgent_schedulers) == [id(quiet.runtime.agent)]
    finally:
        supervisor._executor.shutdown(wait=True)


def test_planner_never_blocks_on_cold_builds_and_reticks_while_work_settles(monkeypatch):
    supervisor, clock, events = _supervisor_with_ready_owners(monkeypatch, slots=8, owners=2)
    pending = Future()
    supervisor._owner_warmups = {("feishu", "user", "ou_m1_lane"): pending}
    allowed, real_wait = [], concurrent.futures.wait
    monkeypatch.setattr(concurrent.futures, "wait",
                        lambda futures, timeout=None: allowed.append(timeout) or real_wait(futures, timeout=timeout))
    supervisor._settle_owner_warmups(supervisor._owner_warmups)
    # 慢构建只让出一小段（原 0.5 秒），不拖住整拍：核对它答应等多久，不量这台机器实际用了多久。
    assert allowed == [0.05] and supervisor._owner_warmups
    supervisor._submit_ready_thread_ticks()
    assert supervisor._thread_plan_remaining >= 1  # 预热在途：主循环按分片节拍续拍
    pending.set_result(None)
    supervisor._settle_owner_warmups(supervisor._owner_warmups)
    assert not supervisor._owner_warmups
    supervisor._inflight.clear()
    supervisor._inflight[(loops._BASE_SCHEDULER_KEY, loops._SCHEDULER_LANE_ID)] = Future()
    supervisor._scheduler_lane_owners = {loops._BASE_SCHEDULER_KEY, "gone-owner"}
    supervisor._submit_ready_thread_ticks()
    assert supervisor._thread_plan_remaining >= 1  # 调度车道在途同样按分片节拍收割
    assert supervisor._scheduler_lane_owners == {loops._BASE_SCHEDULER_KEY}  # 已不在途的键被剔除


@pytest.mark.parametrize("owner", OWNERS)
def test_lane_slices_advance_history_directly_for_feishu_and_main(tmp_path, monkeypatch, owner):
    # 规划线程独占 Gateway 单工历史修复的状态；调度车道在后台池里只走本 owner 仓库自己的历史分片。
    # 放宽单片墙钟上限：主机负载下一片也走完整轮，断言只看历史分片走哪条路。
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 60_000)
    agent, _repo, _job = _case(tmp_path, owner)
    service = agent.scheduler_service
    gateway_calls = []
    service._gateway_history_repair = lambda **kw: gateway_calls.append(kw) or {"complete": False}
    service._tick_progress = SchedulerTickProgress()
    service.prepare_tick_slice(now=time.time(), deadline=time.monotonic() + 30, limit=16, direct_history=True)
    assert gateway_calls == [] and service._tick_progress.phase == 0
    service.prepare_tick_slice(now=time.time(), deadline=time.monotonic() + 30, limit=16)
    assert len(gateway_calls) == 1
