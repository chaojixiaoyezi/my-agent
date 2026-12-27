"""S3-3：长等待之前退役本线程作用域里的闲置 SQLite 缓存连接。

锁定：
- release_idle_scope_connections 只关本线程作用域的闲置项：在用项、别的线程、没有作用域时都不动；作用域照常可用。
- 模型发送点（_generate_and_remember）在 backend.generate 之前、有界调用（call_with_deadline）在等待 worker 之前、
  工具批（execute_work_items）在等待 Future 之前都已归还闲置项。
- 工具 Future 的等待（await_tool_futures_steps）在同步阻塞与每次停泊之前、无调度器的并行段在等待线程池之前、
  有调度器的串行项在等待 Future 之前都已归还闲置项。
"""
from __future__ import annotations

import contextvars
import sqlite3
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation
from agent_py_agent.agent.agent_core.tool_loop import round_execution, tool_wait_input
from agent_py_agent.agent.backends.bounded_call import call_with_deadline
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.io.sqlite_scope import (
    release_idle_scope_connections,
    scoped_connection,
    sqlite_connection_factory,
    sqlite_connection_scope,
)
from agent_py_agent.agent.tooling.owner_tool_scheduler import execute_work_items
from agent_py_agent.tests._tool_runtime_harness import run_tool_steps


# LLM: Q-26：进程级 SQLite 缓存额度与跨线程停放栈在同一进程的测试之间共用；先跑的测试留下的闲置连接会占满缓存名额
#   （本文件的连接归还时就不再缓存），也会混进退役计数。每个用例开始前按闲置期限到期回收一遍。
# 函数用途: 用例开始前回收同进程别的测试留下的闲置与停放连接。
@pytest.fixture(autouse=True)
def _retire_leftover_idle_connections():
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)


def _lease(path):
    return scoped_connection(path, False, lambda: sqlite3.connect(path, factory=sqlite_connection_factory()))


def _cache_one(path):
    with _lease(path) as conn:
        conn.execute("SELECT 1").fetchone()


def _idle_entries():
    scope = sqlite_scope._SQLITE_ACTIVE_SCOPE.get()
    return [entry for entry in scope.entries.values() if not entry.in_use]


def test_only_idle_entries_of_the_own_scope_are_released(tmp_path):
    assert release_idle_scope_connections() == 0  # 没有作用域
    with sqlite_connection_scope(True):
        _cache_one(tmp_path / "idle.db")
        with _lease(tmp_path / "busy.db") as busy:
            assert len(_idle_entries()) == 1
            seen = []
            worker = threading.Thread(target=lambda: seen.append(release_idle_scope_connections()))
            worker.start()
            worker.join()
            assert seen == [0] and len(_idle_entries()) == 1  # 别的线程不能动本作用域
            assert release_idle_scope_connections() == 1
            assert _idle_entries() == []
            assert busy.execute("SELECT 1").fetchone() == (1,)  # 在用项照常可用
        # 作用域照常存活：重新缓存、再次归还。
        _cache_one(tmp_path / "idle.db")
        assert len(_idle_entries()) == 2


def test_model_send_point_releases_idle_connections_before_generate(tmp_path):
    observed = []

    class Backend:
        def generate(self, prompt, **kwargs):
            observed.append(len(_idle_entries()))
            return SimpleNamespace(text="ok")

    state = SimpleNamespace(params=None, liveness=None)
    with sqlite_connection_scope(True):
        _cache_one(tmp_path / "model.db")
        assert len(_idle_entries()) == 1
        tool_model_generation._generate_and_remember(Backend(), "prompt", state, {})
    assert observed == [0]


def test_bounded_call_releases_idle_connections_before_waiting(tmp_path):
    observed = []
    with sqlite_connection_scope(True):
        _cache_one(tmp_path / "bounded.db")
        scope = sqlite_scope._SQLITE_ACTIVE_SCOPE.get()

        def operation():
            observed.append(sum(not entry.in_use for entry in scope.entries.values()))
            return "done"

        assert call_with_deadline(operation, deadline=time.monotonic() + 10, resource_key=("s3-3", id(observed)),
                                  purpose="test") == "done"
    assert observed == [0]


def test_tool_batch_releases_idle_connections_before_waiting(tmp_path):
    observed = []

    def submit(item):
        future = Future()
        future.set_result(item)
        return future

    def await_futures(futures):
        observed.append(len(_idle_entries()))
        return [future.result() for future in futures]

    with sqlite_connection_scope(True):
        _cache_one(tmp_path / "tools.db")
        assert execute_work_items(["a", "b"], submit, await_futures=await_futures) == ["a", "b"]
    assert observed == [0]


@pytest.mark.parametrize("enabled", [False, True])
def test_release_without_cached_entries_is_a_no_op(enabled):
    with sqlite_connection_scope(enabled):
        assert release_idle_scope_connections() == 0


class _ObservedFuture(Future):
    """等待方调用 result() 的那一刻记下本线程作用域里的闲置项数。"""

    def __init__(self, observed):
        super().__init__()
        self.observed = observed

    def result(self, timeout=None):
        self.observed.append(len(_idle_entries()))
        return super().result(timeout)


def _wait_request():
    return SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace(tool_wait_input_reply_enabled=False)),
                           params=SimpleNamespace(cancellation_token=None))


@pytest.mark.parametrize("park", [False, True], ids=["blocking", "parked"])
def test_tool_future_wait_releases_idle_connections_before_waiting(tmp_path, park):
    observed = []
    future = _ObservedFuture(observed)
    with sqlite_connection_scope(True):
        _cache_one(tmp_path / "wait.db")
        steps = tool_wait_input.await_tool_futures_steps(_wait_request(), [future], park=park)
        if park:
            next(steps)  # 停泊点
            observed.append(len(_idle_entries()))
            future.set_result("done")
            resume = lambda: steps.send(None)  # noqa: E731
        else:
            future.set_result("done")
            resume = lambda: next(steps)  # noqa: E731
        with pytest.raises(StopIteration) as stopped:
            resume()
    assert stopped.value.value == ["done"]
    assert observed and observed[0] == 0


def test_owned_serial_tool_releases_idle_connections_before_waiting(tmp_path, monkeypatch):
    observed = []

    def submit(request, scheduler, item):
        future = _ObservedFuture(observed)
        future.set_result("executed")
        return future

    monkeypatch.setattr(round_execution, "scheduler_for_agent", lambda agent: object())
    monkeypatch.setattr(round_execution, "wait_input_reply_enabled", lambda request: False)
    monkeypatch.setattr(round_execution, "_capture_parallel_thread_context", lambda agent: None)
    monkeypatch.setattr(round_execution, "_request_tool_snapshot", lambda request: None)
    monkeypatch.setattr(round_execution, "_is_control_lane_call", lambda call, snapshot: False)
    monkeypatch.setattr(round_execution, "_submit_round_item", submit)
    work = SimpleNamespace(idx=0, call=SimpleNamespace(call_id="call-1"))
    with sqlite_connection_scope(True):
        _cache_one(tmp_path / "serial.db")
        assert run_tool_steps(round_execution._execute_owned_serial_steps, _wait_request(), work) == "executed"
    assert observed == [0]


def test_parallel_segment_without_scheduler_releases_idle_connections_while_waiting(tmp_path, monkeypatch):
    scopes = []

    def idle_seen_by_worker():
        # 工具线程轮询等待方作用域：归还发生在提交之后、等待之前，最多等 5 秒。
        deadline = time.monotonic() + 5
        while True:
            idle = sum(not entry.in_use for entry in list(scopes[0].entries.values()))
            if not idle or time.monotonic() > deadline:
                return idle
            time.sleep(0.005)

    def work_item(request, idx, call, context, queued, *, bulkhead=False):
        return SimpleNamespace(captured_context=contextvars.copy_context(), run=idle_seen_by_worker)

    monkeypatch.setattr(round_execution, "scheduler_for_agent", lambda agent: None)
    monkeypatch.setattr(round_execution, "wait_input_reply_enabled", lambda request: False)
    monkeypatch.setattr(round_execution, "_capture_parallel_thread_context", lambda agent: SimpleNamespace(promoted=[]))
    monkeypatch.setattr(round_execution, "_round_work_item", work_item)
    with sqlite_connection_scope(True):
        _cache_one(tmp_path / "parallel.db")
        scopes.append(sqlite_scope._SQLITE_ACTIVE_SCOPE.get())
        assert run_tool_steps(round_execution._execute_parallel_segment_steps, _wait_request(), ["a", "b"], start_idx=0, bulkhead=False) == [0, 0]
