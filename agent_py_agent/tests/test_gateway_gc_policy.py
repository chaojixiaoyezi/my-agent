"""网关进程对 3.14t 循环回收只做一件事：放宽自动回收的门槛；从不冻结 GC 永久代。

3.14t 的回收器只要见过 gc.freeze()，之后每次回收都跳过“从已知根做存活标记”这一遍（带预取），冻结之后新建的对象改走两遍
无预取的遍历。网关的对象绝大多数在开始服务之后才建成，冻结启动那几十万个得不偿失：合成堆 400 万对象时全停顿约长一倍。
预热之后再冻结也不行：owner 池里始终有可淘汰的 Agent 环，那一刻还活着、之后被淘汰的环会冻到进程退出（第 4 批盲审 R6）。

进程入口只调一件事：净新增满 50 万个容器对象才考虑自动回收。默认门槛随存活数的四分之一放大，百万对象的堆上，几十个窗口平时的
一收一放就会触发一次全停顿。

锁定：
- 服务循环跑多久都不冻结、不解冻、不主动回收；
- 服务期间建成、随后被丢弃的引用环照常被循环回收；
- 平时几十万个对象的起伏不触发自动回收，环真的堆积时照常自动回收。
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


# 每拍把单调钟拨快一小时：循环自始至终不碰回收器。
def test_the_service_loop_never_freezes_or_collects_however_long_it_runs(service_loop, monkeypatch):
    clock, run = service_loop
    calls = []
    monkeypatch.setattr(gc, "freeze", lambda: calls.append("freeze"))
    monkeypatch.setattr(gc, "unfreeze", lambda: calls.append("unfreeze"))
    monkeypatch.setattr(gc, "collect", lambda *args: calls.append("collect") or 0)

    def tick(count):
        calls.append("tick")
        clock.shift += 3600.0
        return {"summary": "done"} if count == 3 else None

    assert run(tick) == {"summary": "done"}
    assert calls == ["tick", "tick", "tick"]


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

    assert run(tick) == {"summary": "done"}
    assert collected == [True], "服务期间被丢弃的引用环照常回收，不会冻到进程退出"


@pytest.fixture
def automatic_collections(monkeypatch):
    """执行网关进程入口的最前面几步，之后统计解释器自动发起的回收；结束时恢复门槛。"""
    previous = gc.get_threshold()

    class _Stop(Exception):
        pass

    def stop(_args):
        raise _Stop

    monkeypatch.setattr(gateway_process, "startup_checkpoint", lambda: None)
    monkeypatch.setattr(gateway_process, "make_agent", stop)
    started = []

    def on_gc(phase, _info):
        if phase == "start":
            started.append(None)

    try:
        with pytest.raises(_Stop):
            gateway_process._run_standalone_gateway(SimpleNamespace(), None)
        gc.collect()
        gc.callbacks.append(on_gc)
        yield started
    finally:
        gc.callbacks.remove(on_gc)
        gc.set_threshold(*previous)


# 50 个活跃窗口平时一收一放就有二三十万个容器对象；这种起伏不值得停下所有线程。
def test_ordinary_turnover_does_not_stop_the_world(automatic_collections):
    for _ in range(3):
        held = [[] for _ in range(300_000)]
        del held
    assert automatic_collections == []


# 真有环在堆积时照常自动回收，不需要谁来调用 gc.collect()。
def test_piling_up_cycles_are_still_collected_automatically(automatic_collections):
    class _Node:
        pass

    first = _Node()
    first.me = first
    dropped = weakref.ref(first)
    del first
    for _ in range(1_500_000):
        cycle = []
        cycle.append(cycle)
    assert automatic_collections
    assert dropped() is None
