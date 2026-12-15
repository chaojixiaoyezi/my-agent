"""共享监控池的生产接线、全局准入及请求 Context 的真实线程回收合同。"""
from __future__ import annotations

import gc
import os
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import ContextVar
from functools import partial
from pathlib import Path

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.managed_owner_runtime import managed_owner_pool_for_agent
from agent_py_agent.agent.owner_scoped_pool import _close_agent_mcp_clients
from agent_py_agent.agent.scheduler import monitor_pool as monitor
from agent_py_agent.agent.scheduler.execution import _run_with_claim_interrupts
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_gateway_owner_retention import retire_unpinned_managed


def _shared(workers=2, queue=2):
    factory = getattr(monitor, "shared_monitor_pool", None)
    assert callable(factory), "生产组合根需要唯一的进程监控池工厂"
    return factory(max_workers=workers, queue_limit=queue)




def test_concurrent_factory_creation_and_repeated_use_share_workers(tmp_path):
    with ThreadPoolExecutor(max_workers=8) as callers:
        pools = list(callers.map(lambda _: _shared(), range(32)))
    pool = pools[0]
    assert all(other is pool for other in pools)
    for index in range(20):
        assert _shared() is pool
        assert pool.submit(tmp_path, "monitor", str(index), lambda: "done").result(timeout=10) == "done"
        # Future 先唤醒 result() 的调用方，再运行归还占位的回调。每轮都核对归还再复用同一键。
        deadline = time.monotonic() + 1
        while True:
            with pool._lock:
                if not pool._pending:
                    break
            assert time.monotonic() < deadline, f"第 {index + 1} 轮结束后仍未归还监控占位"
            time.sleep(0.001)
    assert len(pool._executor._threads) <= 2
    assert pool._capacity == 4 and not pool._pending
    assert all(not thread.daemon for thread in pool._executor._threads)


@pytest.mark.parametrize("workers,queue", [(3, 2), (2, 3)])
def test_live_pool_reconfigures_in_place_and_closed_pool_can_rebuild(workers, queue):
    first = _shared()
    assert first._shared_limits == (2, 2)
    assert _shared(workers, queue) is first
    assert first._shared_limits == (workers, queue) and not first._closed
    assert first._capacity == workers + queue
    assert first._executor._max_workers == workers
    assert _shared() is first
    assert first._shared_limits == (2, 2) and first._capacity == 4
    first.shutdown()
    replacement = _shared(workers, queue)
    assert replacement is not first and not replacement._closed
    assert first._closed
    assert replacement._shared_limits == (workers, queue)
    assert replacement._capacity == workers + queue


@pytest.mark.parametrize("workers,queue", [(True, 2), (2, False), (0, 2), (2, -1)])
def test_cached_factory_still_validates_limit_types(workers, queue):
    first = _shared()
    with pytest.raises(ValueError):
        _shared(workers, queue)
    assert _shared() is first


@pytest.mark.parametrize("workers,inflight", [(2, 3), (2, 1)])
def test_production_agents_borrow_one_pool_and_owner_retirement_does_not_close_it(tmp_path, workers, inflight):
    agents = []
    try:
        for index in range(3):
            root = tmp_path / f"owner-{index}"
            agents.append(SimpleAgent(AgentConfig(
                model_backend="echo", my_agent_home=str(root / "home"), enable_plugins=False,
                my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id=str(index),
                background_owner_workers=workers, gateway_global_inflight_limit=inflight,
            ), root))
        pools = [agent.scheduler_service.monitor_pool for agent in agents]
        assert all(pool is pools[0] for pool in pools)
        pool = pools[0]
        assert pool._executor._max_workers == workers
        assert pool._capacity == max(workers, inflight)
        assert len({str(agent.home_paths.owner_home_dir) for agent in agents}) == 3
        _close_agent_mcp_clients(agents[0])
        del agents[0]
        gc.collect()
        assert not pool._closed
        assert agents[0].scheduler_service.monitor_pool.submit(
            agents[0].home_paths.owner_home_dir, "still-live", "run", lambda: "done",
        ).result(timeout=10) == "done"
    finally:
        for agent in agents:
            _close_agent_mcp_clients(agent)




def test_shared_admission_is_global_and_duplicate_identity_includes_owner(tmp_path):
    for owner in ("a", "b", "c", "d"):
        (tmp_path / owner).mkdir()
    pool = _shared(1, 2)
    entered, release = threading.Event(), threading.Event()

    def blocking():
        entered.set()
        assert release.wait(timeout=10)
        return "first"

    try:
        first = pool.submit(tmp_path / "a", "same", "a1", blocking)
        assert entered.wait(timeout=10)
        duplicate = pool.submit(tmp_path / "a", "same", "a2", lambda: "unexpected")
        second = pool.submit(tmp_path / "b", "same", "b1", lambda: "second")
        cancelled = pool.submit(tmp_path / "c", "same", "c1", lambda: "unexpected")
        full = pool.submit(tmp_path / "d", "same", "d1", lambda: "unexpected")
        assert duplicate.done() and duplicate.result()["reason"] == "already_running"
        assert full.done() and full.result()["reason"] == "queue_full"
        assert not second.done() and cancelled.cancel()
        replacement = pool.submit(tmp_path / "d", "same", "d2", lambda: "replacement")
        assert not replacement.done()
        release.set()
        assert first.result(timeout=10) == "first"
        assert second.result(timeout=10) == "second"
        assert replacement.result(timeout=10) == "replacement"
        pool._executor.submit(lambda: None).result(timeout=10)
        assert not pool._pending
    finally:
        release.set()


def test_early_cancellation_keeps_pending_until_worker_ack_and_does_not_poison_reuse(tmp_path):
    pool = _shared(1, 1)
    entered, release, early, ran = (threading.Event() for _ in range(4))

    def blocking():
        entered.set()
        assert release.wait(timeout=10)

    try:
        first = pool.submit(tmp_path, "held", "held", blocking)
        assert entered.wait(timeout=10)
        stopped = pool.submit(tmp_path, "cancelled", "cancelled",
            partial(_run_with_claim_interrupts, (), early, ran.set))
        early.set()
        assert not stopped.done() and (str(tmp_path.absolute()), "cancelled") in pool._pending
        release.set()
        first.result(timeout=10)
        with pytest.raises(InterruptedError):
            stopped.result(timeout=10)
        assert not ran.is_set()
        pool._executor.submit(lambda: None).result(timeout=10)
        assert not pool._pending
        assert pool.submit(tmp_path, "cancelled", "next",
            partial(_run_with_claim_interrupts, (), threading.Event(), lambda: "fresh"),
        ).result(timeout=10) == "fresh"
    finally:
        release.set()


class _Request:
    def __init__(self, name):
        self.name = name
