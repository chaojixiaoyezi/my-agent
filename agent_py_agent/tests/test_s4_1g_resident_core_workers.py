"""S4-1g：进程级常驻池的核心工位不随空闲退役。

S3 macOS 门（60 会话）的线程归因里，持久池（模型调用、工具等待、HTTP 请求与车道、gw-exec/gw-ready、孤儿回收、
发现、用量排水）空闲到期就退役、来活再新建，合计约 28 次/min。方案 §2.2：核心常驻 min(池上限, C)，
弹性工位沿用空闲时长退役。

锁定：
- 声明 resident_core 的池在空闲到期后留下 min(池上限, 进程默认) 个工位，之后的提交不再新建线程；
- 不声明的池、或进程默认为 0（非 Gateway 进程）时，空闲工位照旧全部退役；
- Gateway 启动时在容量画像之后按画像的 core_resident_threads 设定进程默认；
- 进程级池都声明了 resident_core。
"""
from __future__ import annotations

import threading
import time

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.concurrency import daemon_executor
from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor

GIB = 1024 ** 3


# 函数用途: 让池长到 count 个工位：同时提交 count 个互相等待的作业，再一起放行。
def _grow(executor, count):
    barrier = threading.Barrier(count + 1)
    release = threading.Event()

    def job():
        barrier.wait(10)
        assert release.wait(10)

    futures = [executor.submit(job) for _ in range(count)]
    barrier.wait(10)
    release.set()
    for future in futures:
        future.result(10)


# 函数用途: 等池的线程集合缩到 expected（空闲到期退役），超时返回实际值。
def _settle(executor, expected, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and len(executor._threads) != expected:
        time.sleep(0.02)
    return len(executor._threads)


def _starts(monkeypatch, prefix):
    started = []
    real_start = threading.Thread.start

    def counting(thread):
        if thread.name.startswith(prefix):
            started.append(thread.name)
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


def test_resident_core_keeps_core_workers_after_idle_timeout(monkeypatch):
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", 2)
    executor = DurableDaemonThreadPoolExecutor(
        max_workers=4, thread_name_prefix="s4-1g-core", idle_timeout_seconds=0.05, resident_core=True)
    try:
        _grow(executor, 4)
        assert _settle(executor, 2) == 2
        time.sleep(0.3)  # 又过了好几个空闲期限：核心工位一直留着。
        assert len(executor._threads) == 2 and all(thread.is_alive() for thread in executor._threads)
        started = _starts(monkeypatch, "s4-1g-core")
        for _ in range(5):
            executor.submit(lambda: None).result(10)
        assert started == []
    finally:
        executor.shutdown(wait=True)


@pytest.mark.parametrize(("resident_core", "default"), [(False, 2), (True, 0)], ids=["not-declared", "no-default"])
def test_idle_workers_still_retire_without_resident_core_or_default(monkeypatch, resident_core, default):
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", default)
    executor = DurableDaemonThreadPoolExecutor(
        max_workers=3, thread_name_prefix="s4-1g-elastic", idle_timeout_seconds=0.05, resident_core=resident_core)
    try:
        _grow(executor, 3)
        assert _settle(executor, 0) == 0
    finally:
        executor.shutdown(wait=True)


def test_core_never_exceeds_the_pool_limit(monkeypatch):
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", 18)
    executor = DurableDaemonThreadPoolExecutor(
        max_workers=2, thread_name_prefix="s4-1g-small", idle_timeout_seconds=0.05, resident_core=True)
    try:
        assert executor._core_worker_count() == 2
        _grow(executor, 2)
        time.sleep(0.3)
        assert len(executor._threads) == 2
    finally:
        executor.shutdown(wait=True)


def test_gateway_start_applies_the_profile_core_count(monkeypatch):
    from agent_py_agent.cli import gateway_process

    monkeypatch.setattr(cp, "_PROFILE", None)
    monkeypatch.setattr(cp, "raise_nofile_soft_limit", lambda: {
        "before": 256, "hard": None, "platform_cap": 245760, "requested": 245760, "attempts": [],
        "effective": 245760, "reason": "raised", "usable": 245760})
    monkeypatch.setattr(cp, "effective_cpu_count", lambda: (18, "physical", []))
    monkeypatch.setattr(cp, "effective_memory_bytes", lambda: (128 * GIB, "physical", []))
    monkeypatch.setattr(cp, "_somaxconn", lambda: 128)
    monkeypatch.setattr(daemon_executor, "_core_resident_threads", 0)
    gateway_process._initialize_capacity_profile()
    gateway_process._apply_core_resident_threads()
    assert daemon_executor._core_resident_threads == 18
    names = gateway_process._cmd_gateway_run_timed.__code__.co_names
    assert names.index("_initialize_capacity_profile") < names.index("_apply_core_resident_threads")
    with pytest.raises(ValueError):
        daemon_executor.apply_core_resident_threads(-1)


def test_process_level_pools_declare_resident_core():
    from agent_py_agent.agent.concurrency.work_item_pool import MODEL_CALL_POOL, TOOL_WAIT_POOL
    from agent_py_agent.agent.conversation import store_usage
    from agent_py_agent.agent.conversation.runtime import _wake_reconcile_discovery_executor
    from agent_py_agent.cli.gateway_loops import _owner_discovery_executor

    pools = (MODEL_CALL_POOL._executor, TOOL_WAIT_POOL._executor, store_usage._USAGE_SOURCE_DRAINS,
             _wake_reconcile_discovery_executor(), _owner_discovery_executor())
    assert all(pool._resident_core for pool in pools)
