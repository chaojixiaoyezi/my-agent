"""S4-1i：常驻核心池的弹性工位按节拍逐个退役，突发负载的间隙里不再整批退役、下一波再整批新建。

S4 门（60 会话）里 daemon_executor._daemon_worker 约 15 次/min 新线程：gateway-http（上限 32、核心 18）与
my-agent-model-pool（上限 512、核心 18）在约 30–60 s 一波的突发之间空闲超过 30 s，弹性部分整批退役，下一波整批新建。锁定：
- 间隙略长于空闲时长的突发负载下，每个间隙至多补建一个工位（基线补建整个弹性部分）；
- 负载停止后仍在有限时间内退回核心数，且从不低于核心数；
- 节拍：弹性数不超过核心数时每个空闲时长放行一个，弹性数更多时按比例缩短；
- 无常驻核心的池（或进程默认核心为 0）照旧空闲到期即退役。
空闲退役本身按时间定义，这里的等待是被测语义的一部分；作业之间的交错仍用屏障。
"""
from __future__ import annotations

import threading
import time

import pytest

from agent_py_agent.agent.concurrency import daemon_executor
from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor


# LLM: 同时提交 count 个互相等待的作业，屏障保证池真的同时需要 count 个工位，再一起放行。
# 函数用途: 制造一波需要 count 个并发工位的突发。
def _burst(executor, count):
    barrier = threading.Barrier(count + 1)

    def job():
        barrier.wait(10)

    futures = [executor.submit(job) for _ in range(count)]
    barrier.wait(10)
    for future in futures:
        future.result(10)


# LLM: 只包 Thread.start 计数，只记本池前缀的工位出生。
# 函数用途: 统计本池在测试期间新建的工位数。
def _starts(monkeypatch, prefix):
    started = []
    real_start = threading.Thread.start

    def counting(thread):
        if thread.name.startswith(prefix):
            started.append(thread.name)
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


# LLM: 轮询线程集合大小直到达到期望或超时；只读，不驱动池。
# 函数用途: 等池的线程数收敛到 expected。
def _settle(executor, expected, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and len(executor._threads) != expected:
        time.sleep(0.01)
    return len(executor._threads)


# LLM: 核心 2、上限 6、空闲 0.2 s，突发间隙 0.25 s（略长于空闲时长，对应门里 30 s 空闲对 30–60 s 一波）。
#   基线每个间隙弹性 4 个全部退役、下一波全部补建；节拍退役每个间隙至多退一个，补建至多一个。
# 函数用途: 证明突发负载下弹性工位的补建是每波 O(1)。
def test_bursts_with_gaps_longer_than_idle_respawn_at_most_one_worker(monkeypatch):
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", 2)
    executor = DurableDaemonThreadPoolExecutor(
        max_workers=6, thread_name_prefix="s4-1i-burst", idle_timeout_seconds=0.2, resident_core=True)
    try:
        _burst(executor, 6)
        started = _starts(monkeypatch, "s4-1i-burst")
        waves = 5
        for _ in range(waves):
            time.sleep(0.25)
            _burst(executor, 6)
        # 名义上每波补建 1 个；给调度抖动留一倍余量，基线每波补建 4 个（共 20 个）。
        assert len(started) <= 2 * waves, started
        assert len(executor._threads) <= 6
    finally:
        executor.shutdown(wait=True)


# LLM: 负载停止后弹性部分逐个退回核心数（4 个弹性、空闲 0.05 s，约 0.2 s 内），之后不再低于核心数。
# 函数用途: 锁定节拍退役仍会收敛、且有核心下限。
def test_paced_pool_returns_to_core_after_load_stops(monkeypatch):
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", 2)
    executor = DurableDaemonThreadPoolExecutor(
        max_workers=6, thread_name_prefix="s4-1i-decay", idle_timeout_seconds=0.05, resident_core=True)
    try:
        _burst(executor, 6)
        assert _settle(executor, 2) == 2
        time.sleep(0.3)
        assert len(executor._threads) == 2 and all(thread.is_alive() for thread in executor._threads)
    finally:
        executor.shutdown(wait=True)


# LLM: 按给定单调时刻逐点核对节拍（不改全进程时钟）：弹性数不超过核心数时间隔为空闲时长；弹性数为核心数 4 倍时为四分之一。
#   线程集合放占位对象只为计数，测试结束清空再关池。
# 函数用途: 锁定节拍公式与放行记账。
def test_pace_interval_follows_core_and_excess(monkeypatch):
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", 2)
    executor = DurableDaemonThreadPoolExecutor(max_workers=16, idle_timeout_seconds=1.0, resident_core=True)
    try:
        executor._threads.update(object() for _ in range(4))
        assert executor._retire_paced(100.0)
        assert not executor._retire_paced(100.99)
        assert executor._retire_paced(101.01)
        executor._threads.update(object() for _ in range(6))
        assert not executor._retire_paced(101.25)
        assert executor._retire_paced(101.27)
    finally:
        executor._threads.clear()
        executor.shutdown(wait=True)


# LLM: 没声明常驻核心或进程默认核心为 0 时节拍不生效：每次到期判定都放行。
# 函数用途: 锁定非常驻池保持原“空闲到期即退役”。
@pytest.mark.parametrize(("resident_core", "default"), [(False, 2), (True, 0)], ids=["not-declared", "no-default"])
def test_pools_without_resident_core_are_not_paced(monkeypatch, resident_core, default):
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", default)
    executor = DurableDaemonThreadPoolExecutor(max_workers=4, idle_timeout_seconds=30.0, resident_core=resident_core)
    try:
        executor._threads.update(object() for _ in range(4))
        assert all(executor._retire_paced(100.0) for _ in range(4))
    finally:
        executor._threads.clear()
        executor.shutdown(wait=True)
