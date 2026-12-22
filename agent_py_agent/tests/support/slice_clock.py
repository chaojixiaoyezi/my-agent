"""时间片测试用的逻辑钟。只换指定模块看到的 time，不动全局 time，同进程的其他线程不受影响。"""
from __future__ import annotations

import time
from types import SimpleNamespace


def slice_clock(monkeypatch, *modules):
    """产品里“一片最多跑多少毫秒”改按 clock.now 计：机器再慢，一片也不会自己到期；要试到期的用例自己推进 clock.now。"""
    clock = SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith("_")})
    clock.now = time.monotonic()
    clock.monotonic = lambda: clock.now
    clock.monotonic_ns = lambda: int(clock.now * 1e9)
    for module in modules:
        monkeypatch.setattr(module, "time", clock)
    return clock
