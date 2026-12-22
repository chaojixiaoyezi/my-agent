"""S4-1h：进程级共享延时调度器空闲时不再 1 s 就退场。

S3 macOS 门（60 会话）的线程归因里，SharedDeferredCalls 的调度线程空闲 1 s 就退场、下一个延时调用再新建，
约 9 次/min。进程级单例改为声明 resident，空闲宽限取持久池的空闲时长；测试或按对象新建的调度器沿用 1 s。

锁定：
- resident 调度器空闲超过 1 s 后仍由同一条线程执行下一个延时调用；
- 不声明的调度器照旧在空闲宽限后退场（原行为，另由 test_takeover_p1_executor_retirement 锁定）；
- fork 后重建时保留 resident；
- 进程级单例都声明了 resident。
"""
from __future__ import annotations

import threading
import time

from agent_py_agent.agent.concurrency import daemon_executor
from agent_py_agent.agent.concurrency.daemon_executor import DeferredCall, SharedDeferredCalls


# 函数用途: 安排一个立即到期的延时调用，返回执行它的线程。
def _run_once(scheduler):
    ran, seen = threading.Event(), []
    scheduler.start(DeferredCall(lambda: (seen.append(threading.current_thread()), ran.set())), 0)
    assert ran.wait(5)
    return seen[0]


def test_resident_scheduler_keeps_its_thread_through_idle_gaps():
    scheduler = SharedDeferredCalls("s4-1h-resident", resident=True)
    first = _run_once(scheduler)
    time.sleep(daemon_executor.DEFERRED_SCHEDULER_IDLE_GRACE_SECONDS + 0.5)
    assert first.is_alive()
    assert _run_once(scheduler) is first


def test_plain_scheduler_still_retires_after_the_short_grace():
    scheduler = SharedDeferredCalls("s4-1h-plain")
    first = _run_once(scheduler)
    first.join(daemon_executor.DEFERRED_SCHEDULER_IDLE_GRACE_SECONDS + 5)
    assert not first.is_alive()
    assert _run_once(scheduler) is not first


def test_fork_reset_keeps_residency():
    scheduler = SharedDeferredCalls("s4-1h-fork", resident=True)
    scheduler._reset_after_fork()
    assert scheduler._resident and scheduler._idle_grace == daemon_executor.RESIDENT_SCHEDULER_IDLE_GRACE_SECONDS


def test_process_level_schedulers_are_resident():
    from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input
    from agent_py_agent.agent.backends import gateway_helpers
    from agent_py_agent.agent.conversation import compact_progress_pulse, store_usage
    from agent_py_agent.agent.gateway_parts import stream_events
    from agent_py_agent.agent.plugin_channel import pool
    from agent_py_agent.agent.tooling import _filesystem_helpers

    schedulers = (daemon_executor.RUNTIME_DEADLINES, _filesystem_helpers._DISCOVERY_DEADLINES, pool._IDLE_CLOSE_TICKS,
                  gateway_helpers._STREAM_WATCHDOG_CALLS, stream_events._THINKING_FLUSH_CALLS,
                  tool_wait_input._input_watermarks._scheduler, compact_progress_pulse._SCHEDULER,
                  store_usage._USAGE_SOURCE_RETRIES)
    assert all(scheduler._resident for scheduler in schedulers)


def test_only_earlier_active_deadline_or_idle_start_needs_a_wake(monkeypatch):
    scheduler = SharedDeferredCalls("ordered-wakes")
    scheduler._thread = threading.current_thread()  # 保持堆不被并发消费。
    monkeypatch.setattr(daemon_executor, "_monotonic", lambda: 100.0)
    wakes = []
    monkeypatch.setattr(scheduler._cv, "notify", lambda: wakes.append(scheduler._heap[0][0]))
    head = DeferredCall(lambda: None)
    scheduler.start(head, 10)
    for _ in range(1000):
        later = DeferredCall(lambda: None)
        scheduler.start(later, 20)
        later.cancel()
    assert wakes == [110.0]
    tail = DeferredCall(lambda: None)
    scheduler.start(tail, 30)
    scheduler.start(tail, 30)
    head.cancel()  # 留下比新任务更早、但已取消的堆顶。
    assert wakes == [110.0]
    scheduler.start(tail, 20)
    scheduler.start(tail, 20)
    scheduler.start(tail, 5)
    tail.cancel()
    assert wakes == [110.0, 120.0, 105.0]
    scheduler.start(DeferredCall(lambda: None), 60)
    assert wakes[-1] == 160.0 and len(wakes) == 4
