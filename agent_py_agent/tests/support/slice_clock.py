"""测试用的逻辑钟。只换指定模块看到的 time，不动全局 time：同进程别的线程、第三方库和标准库的等待都不受影响。"""
from __future__ import annotations

import math
import sys
import threading
import time
from types import SimpleNamespace

import pytest


def module_clock(monkeypatch, *modules, **functions):
    """给定的时钟函数只对这些模块生效，没给的照旧。前面用例留下的后台线程读不到，也用不掉用例排好的时刻。"""
    real = {name: getattr(time, name) for name in dir(time) if not name.startswith("_")}
    clock = SimpleNamespace(**{**real, **functions})
    for module in modules:
        monkeypatch.setattr(module, "time", clock)
    return clock


def slice_clock(monkeypatch, *modules):
    """产品里“一片最多跑多少毫秒”改按 clock.now 计：机器再慢，一片也不会自己到期；要试到期的用例自己推进 clock.now。

    起点只留到 1/1024 秒：尾数太长时加 300 再减回来可能是 299.99…，“刚好到期”的用例会随开机时长偶发不过。
    也不能截到整秒：没换钟的模块看真实时间，起点慢半秒，它们会以为期限已经过了。
    """
    clock = module_clock(monkeypatch, *modules, now=math.floor(time.monotonic() * 1024) / 1024,
                         monotonic=lambda: clock.now, monotonic_ns=lambda: int(clock.now * 1e9))
    return clock


def hang_past_deadline(clock, seconds):
    """假供应商用：这次请求的期限到点，然后一直挂着，直到宿主放弃它并中断本线程；它迟到的结果不该再被采用。"""
    from agent_py_agent.agent.concurrency.interrupt import register_interrupt_callback

    cut = threading.Event()
    with register_interrupt_callback(cut.set):
        clock.now += seconds
        cut.wait()


@pytest.fixture
def product_clock(monkeypatch):
    """期限要穿过很多产品模块时用：本仓代码（含用例里才导入的模块）看到的 time.monotonic 都是 clock.now，用例推进它才走。

    标准库和第三方库照旧看真实时间，事件和条件变量的等待也是真的等。夹具结束后，已经拿走这个函数的模块自动回到真实时间。
    某个线程要走得比别人快时，在那个线程里设 clock.local.now。
    """
    real = time.monotonic
    clock = SimpleNamespace(now=real(), local=threading.local(), active=True)

    def monotonic():
        ours = clock.active and sys._getframe(1).f_globals.get("__name__", "").startswith("agent_py_agent.")
        return getattr(clock.local, "now", clock.now) if ours else real()

    monkeypatch.setattr(time, "monotonic", monotonic)
    for name, module in list(sys.modules.items()):
        if name.startswith("agent_py_agent.") and name != __name__ and getattr(module, "monotonic", None) is real:
            monkeypatch.setattr(module, "monotonic", monotonic)
    yield clock
    clock.active = False
