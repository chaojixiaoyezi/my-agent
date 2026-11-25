"""S4-1e：网关历史修复的并行轮次改用常驻守护池，不再每轮新建线程池。

S3 macOS 门（60 会话、3.14t）里每轮多于一个修复作业就新建一个按调用线程命名的 ThreadPoolExecutor，
作业做完全部退出，下一轮再建（方案 C7 的 history repair 线程生灭）。

锁定：
- 多轮并行修复复用池里的工位：新建的修复线程不超过并行上限。
- 一轮的全部作业做完才返回，返回值仍是本轮作业数；作业在调用方上下文的副本里运行。
- 修复作业不能在同一个池里等池（池满会互等死锁）：嵌套调用在取作业之前报错，不留下占着运行位的作业。
"""
from __future__ import annotations

import threading
import time
from contextvars import ContextVar

import pytest

from agent_py_agent.agent.gateway_parts import request_context

_PROBE: ContextVar[str | None] = ContextVar("s4_1e_probe", default=None)


@pytest.fixture(autouse=True)
def _clean_repair_state():
    with request_context._HISTORY_REPAIR_LOCK:
        request_context._HISTORY_REPAIR_QUEUE.clear()
        request_context._HISTORY_REPAIR_RUNNING.clear()
    yield
    with request_context._HISTORY_REPAIR_LOCK:
        request_context._HISTORY_REPAIR_QUEUE.clear()
        request_context._HISTORY_REPAIR_RUNNING.clear()


def _queue(count, tag):
    with request_context._HISTORY_REPAIR_LOCK:
        for index in range(count):
            request_context._HISTORY_REPAIR_QUEUE[("root", f"{tag}-{index}")] = (object(), 0, 0.0, "")


def _install(monkeypatch, seen, *, hold=None):
    def repair(job):
        key = job[0]
        try:
            seen.append((key[1], threading.current_thread().name, _PROBE.get()))
            if hold is not None:
                hold(job)
        finally:
            with request_context._HISTORY_REPAIR_LOCK:
                request_context._HISTORY_REPAIR_RUNNING.discard(key)

    monkeypatch.setattr(request_context, "_maintain_history_repair", repair)


def _wait(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _count_starts(monkeypatch):
    # 修复用的线程：池工位（history-repair_N），或旧实现按调用线程名命名的每轮线程池工位。
    started = []
    original = threading.Thread.start
    prefixes = ("history-repair", f"{threading.current_thread().name}_")

    def counting(self):
        if self.name.startswith(prefixes):
            started.append(self.name)
        return original(self)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


# (e1) 10 轮、每轮 3 个作业：新建的修复线程不超过并行上限，全部作业在池工位上做完。
def test_parallel_rounds_reuse_pool_workers(monkeypatch):
    seen = []
    _install(monkeypatch, seen)
    started = _count_starts(monkeypatch)
    for round_index in range(10):
        _queue(3, f"r{round_index}")
        assert request_context.maintain_gateway_history_repairs(limit=4) == 3
    assert len(seen) == 30
    assert len(started) <= request_context._HISTORY_REPAIR_PARALLELISM, started
    assert all(name.startswith("history-repair") for _key, name, _probe in seen)


# (e2) 一轮的作业都做完才返回；作业看得到调用方的上下文变量。
def test_round_waits_for_every_job_and_sees_the_caller_context(monkeypatch):
    seen, release, result = [], threading.Event(), []

    def hold(job):
        if job[0][1] == "r-1":
            assert release.wait(5)

    def call():
        _PROBE.set("lane")
        result.append(request_context.maintain_gateway_history_repairs())

    _install(monkeypatch, seen, hold=hold)
    _queue(2, "r")
    caller = threading.Thread(target=call)
    caller.start()
    assert _wait(lambda: len(seen) == 2)
    time.sleep(0.1)
    assert result == []  # 慢作业未完成前不返回
    release.set()
    caller.join(5)
    assert result == [2]
    assert [probe for _key, _name, probe in seen] == ["lane", "lane"]


# (e3) 池内作业再发起一轮会报错，不在自己的池里等；新排队的作业仍在队列里，没有被取走后搁浅在运行集合。
def test_nested_round_inside_a_pool_job_is_rejected(monkeypatch):
    seen, errors = [], []

    def hold(job):
        if job[0][1] == "outer-0":
            _queue(2, "inner")
            try:
                request_context.maintain_gateway_history_repairs()
            except RuntimeError as error:
                errors.append(str(error))

    _install(monkeypatch, seen, hold=hold)
    _queue(2, "outer")
    assert request_context.maintain_gateway_history_repairs() == 2
    assert errors and "own worker pool" in errors[0]
    with request_context._HISTORY_REPAIR_LOCK:
        assert set(request_context._HISTORY_REPAIR_QUEUE) == {("root", "inner-0"), ("root", "inner-1")}
        assert not request_context._HISTORY_REPAIR_RUNNING
