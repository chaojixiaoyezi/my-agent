"""测试用的逻辑钟。只换指定模块看到的 time，不动全局 time：同进程别的线程、第三方库和标准库的等待都不受影响。"""
from __future__ import annotations

import time
from types import SimpleNamespace


def module_clock(monkeypatch, *modules, **functions):
    """给定的时钟函数只对这些模块生效，没给的照旧。前面用例留下的后台线程读不到，也用不掉用例排好的时刻。"""
    real = {name: getattr(time, name) for name in dir(time) if not name.startswith("_")}
    clock = SimpleNamespace(**{**real, **functions})
    for module in modules:
        monkeypatch.setattr(module, "time", clock)
    return clock


def slice_clock(monkeypatch, *modules):
    """产品里“一片最多跑多少毫秒”改按 clock.now 计：机器再慢，一片也不会自己到期；要试到期的用例自己推进 clock.now。"""
    clock = module_clock(monkeypatch, *modules, now=time.monotonic(),
                         monotonic=lambda: clock.now, monotonic_ns=lambda: int(clock.now * 1e9))
    return clock
