"""S4-1d：停止回调（关闭当前阻塞连接等）改由常驻守护池执行，不再每次停止新建线程。

S3 macOS 门（60 会话、3.14t）里 `_run_interrupt_callbacks_bounded` 每次新建一个 interrupt-cleanup 线程，
约占全部线程创建的 9.5%。

锁定：
- 依次的停止回调批复用池里的工位，不再每次新建线程。
- 慢回调不拖住调用方：调用方至多等 _GRACEFUL_INTERRUPT_TIMEOUT_SECONDS，回调在池里照常跑完。
- 回调在调用方上下文的副本里运行；回调里设置的上下文变量不留给下一批，也不回流到调用方。
"""
from __future__ import annotations

import threading
import time
from contextvars import ContextVar

from agent_py_agent.agent.concurrency import interrupt

_PROBE: ContextVar[str | None] = ContextVar("s4_1d_probe", default=None)


def _wait(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _count_starts(monkeypatch):
    started = []
    original = threading.Thread.start

    def counting(self):
        if self.name.startswith("interrupt-cleanup"):
            started.append(self.name)
        return original(self)

    monkeypatch.setattr(threading.Thread, "start", counting)
    return started


# (d1) 20 批依次的停止回调，新建的回调线程不超过 1 个。
def test_sequential_callback_batches_reuse_pool_workers(monkeypatch):
    started = _count_starts(monkeypatch)
    ran = []
    for index in range(20):
        interrupt._run_interrupt_callbacks_bounded((lambda index=index: ran.append(index),))
        assert _wait(lambda index=index: index in ran)
        assert _wait(lambda: interrupt._interrupt_cleanups()._work_queue.has_spare_worker())
    assert ran == list(range(20))
    assert len(started) <= 1, started


# (d2) 慢回调不拖住调用方，回调在池里照常跑完。
def test_slow_callback_does_not_hold_the_caller(monkeypatch):
    release, finished = threading.Event(), threading.Event()

    def slow():
        release.wait(5)
        finished.set()

    started_at = time.monotonic()
    interrupt._run_interrupt_callbacks_bounded((slow,))
    waited = time.monotonic() - started_at
    assert waited < interrupt._GRACEFUL_INTERRUPT_TIMEOUT_SECONDS + 1.0
    assert not finished.is_set()
    release.set()
    assert finished.wait(5)


# (d3) 回调看得到调用方的上下文变量；回调里改的值既不留给下一批，也不回流到调用方。
def test_callbacks_run_in_a_copy_of_the_caller_context():
    seen = []

    def observe():
        seen.append(_PROBE.get())
        _PROBE.set("set-inside-callback")

    token = _PROBE.set("stopper")
    try:
        interrupt._run_interrupt_callbacks_bounded((observe,))
        assert _wait(lambda: len(seen) == 1)
        assert _PROBE.get() == "stopper"
    finally:
        _PROBE.reset(token)
    interrupt._run_interrupt_callbacks_bounded((observe,))
    assert _wait(lambda: len(seen) == 2)
    assert seen == ["stopper", None]
