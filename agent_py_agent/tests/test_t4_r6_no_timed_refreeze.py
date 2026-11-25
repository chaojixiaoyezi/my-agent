"""第 4 批三方盲审 R6（T4-06）：服务循环不再在预热之后定时重冻 GC 永久代。

S4-6a 在服务循环运行满 600 s 后做一次 gc.collect(); gc.freeze()。开始服务以后，owner 池里始终有可淘汰的 Agent 环
（Agent ↔ FinalizationService、SubagentLifecycleService）：那一刻还活着、之后被淘汰的环一旦冻进永久代，进程退出前
都不会被回收；自由线程构建上那一次全量回收还是一次加载期的停顿。S4-6 的兜底要求“只冻结确定长寿的对象”，开始服务
以后没有一个时刻满足，所以撤掉定时重冻，只保留启动时那次 freeze（退出时 unfreeze）。

锁定：
- 服务循环跑多久都只在启动时 freeze 一次、退出时 unfreeze 一次，中途不回收、不再冻结；
- 服务期间建成、随后被丢弃的引用环照常被循环回收（定时重冻会把它冻住，直到退出）。
"""
from __future__ import annotations

import gc
import time
import weakref
from types import SimpleNamespace

import pytest

from agent_py_agent.cli import gateway_process


class _Clock:
    """gateway_process 看到的 time：单调钟可以拨快，sleep 不睡，其余照旧。"""

    def __init__(self):
        self.shift = 0.0

    def monotonic(self):
        return time.monotonic() + self.shift

    @staticmethod
    def sleep(_seconds):
        return None

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def service_loop(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(gateway_process, "time", clock)
    monkeypatch.setattr(gateway_process, "_gateway_context_process_identity", lambda context: {})
    context = SimpleNamespace(config=None, paths=SimpleNamespace(stop_request=tmp_path / "no-stop"),
                              process_started_at=0)

    # 函数用途: 跑一次服务循环；每拍调用 on_tick(第几拍)，它返回非 None 时循环以该值结束。
    def run(on_tick):
        ticks = []

        def drain(*_args):
            ticks.append(None)
            return on_tick(len(ticks))

        monkeypatch.setattr(gateway_process, "drain_for_requested_restart", drain)
        return gateway_process._run_gateway_service_loop(context)

    return clock, run


# 每拍把单调钟拨快一小时：循环只在启动时冻结一次、退出时解冻一次，中途没有回收与再冻结。
def test_the_service_loop_freezes_only_at_startup_however_long_it_runs(service_loop, monkeypatch):
    clock, run = service_loop
    calls = []
    monkeypatch.setattr(gateway_process.gc, "freeze", lambda: calls.append("freeze"))
    monkeypatch.setattr(gateway_process.gc, "unfreeze", lambda: calls.append("unfreeze"))
    monkeypatch.setattr(gateway_process.gc, "collect", lambda *args: calls.append("collect") or 0)

    def tick(count):
        calls.append("tick")
        clock.shift += 3600.0
        return {"summary": "done"} if count == 3 else None

    assert run(tick) == {"summary": "done"}
    assert calls == ["freeze", "tick", "tick", "tick", "unfreeze"]


# 第一拍建一个引用环并留着（模拟 owner 池里还活着的 Agent 环），拨快一小时；第二拍丢掉它再回收：照常回收。
def test_a_cycle_dropped_while_serving_is_still_collected(service_loop):
    clock, run = service_loop
    holder, refs, collected = [], [], []

    class _Node:
        pass

    def tick(count):
        if count == 1:
            first, second = _Node(), _Node()
            first.peer, second.peer = second, first
            holder.append(first)
            refs.append(weakref.ref(first))
            clock.shift += 3600.0
            return None
        holder.clear()
        gc.collect()
        collected.append(refs[0]() is None)
        return {"summary": "done"}

    gc.unfreeze()
    try:
        assert run(tick) == {"summary": "done"}
    finally:
        gc.unfreeze()
    assert collected == [True], "服务期间被丢弃的引用环照常回收，不会冻到进程退出"
