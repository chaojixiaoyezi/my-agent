"""WB-P5 #7：GC 停顿计量的分代累计、多秒档位与慢停顿留存。

直接驱动回调 _on_gc（回调签名与解释器 gc.callbacks 一致），时钟用模块导入时绑定的 _monotonic 替身；
驱动期间关闭自动回收，避免真实回收插进替身时钟序列。模块级状态逐项换成新副本，测试结束自动还原。
"""
from __future__ import annotations

import gc
from collections import deque

import pytest

from agent_py_agent.agent.observability import gc_pause_meter


@pytest.fixture
def driven_meter(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(gc_pause_meter, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(gc_pause_meter, "_state", {"installed": True, "started_at": None, "count": 0,
                                                   "total_seconds": 0.0, "max_seconds": 0.0})
    monkeypatch.setattr(gc_pause_meter, "_buckets", [0] * len(gc_pause_meter._buckets))
    monkeypatch.setattr(gc_pause_meter, "_recent", deque(maxlen=gc_pause_meter._RECENT_PAUSE_LIMIT_COUNT))
    monkeypatch.setattr(gc_pause_meter, "_slow_recent", deque(maxlen=gc_pause_meter._RECENT_PAUSE_LIMIT_COUNT),
                        raising=False)
    monkeypatch.setattr(gc_pause_meter, "_by_generation", {0: [0, 0.0, 0.0], 1: [0, 0.0, 0.0], 2: [0, 0.0, 0.0]},
                        raising=False)
    enabled = gc.isenabled()
    gc.disable()

    def pause(started: float, finished: float, generation: int) -> None:
        clock[0] = started
        gc_pause_meter._on_gc("start", {"generation": generation, "collected": 0, "uncollectable": 0})
        clock[0] = finished
        gc_pause_meter._on_gc("stop", {"generation": generation, "collected": 0, "uncollectable": 0})

    try:
        yield pause
    finally:
        if enabled:
            gc.enable()


def test_snapshot_reports_generations_and_multi_second_buckets(driven_meter):
    driven_meter(10.0, 11.5, 2)
    driven_meter(20.0, 20.3, 0)
    driven_meter(30.0, 42.0, 1)
    driven_meter(50.0, 50.0005, 0)

    snapshot = gc_pause_meter.snapshot()
    assert {"installed", "count", "total_ms", "max_ms", "buckets"} <= set(snapshot)
    assert snapshot["count"] == 4 and snapshot["max_ms"] == 12000.0
    buckets = snapshot["buckets"]
    for name in ("le_1ms", "le_5ms", "le_10ms", "le_25ms", "le_50ms", "le_100ms", "le_250ms"):
        assert name in buckets
    assert buckets["le_1ms"] == 1 and buckets["le_500ms"] == 1 and buckets["le_2500ms"] == 1
    assert buckets["gt_10000ms"] == 1 and sum(buckets.values()) == 4
    generations = snapshot["by_generation"]
    assert generations["gen2"] == {"count": 1, "total_ms": 1500.0, "max_ms": 1500.0}
    assert generations["gen1"] == {"count": 1, "total_ms": 12000.0, "max_ms": 12000.0}
    assert generations["gen0"]["count"] == 2 and generations["gen0"]["max_ms"] == 300.0
    assert generations["gen0"]["total_ms"] == pytest.approx(300.5, abs=0.001)


def test_slow_and_gen2_pauses_stay_visible_after_many_small_collections(driven_meter):
    driven_meter(5.0, 5.15, 0)          # 3.14t 的全量回收报 0 代：按时长认作慢停顿
    driven_meter(10.0, 10.004, 2)       # 2 代回收无论长短都留存
    for index in range(600):            # 超过最近记录上限（512）的小回收
        started = 20.0 + index * 0.01
        driven_meter(started, started + 0.0001, 0)
    driven_meter(27.0, 27.2, 0)         # 仍在最近记录里的慢停顿只算一次

    assert gc_pause_meter._RECENT_PAUSE_LIMIT_COUNT < 600
    small_total_ms = 511 * 0.1           # 最近记录里另外 511 次小回收
    assert gc_pause_meter.pause_ms_between(4.0, 30.0) == pytest.approx(150.0 + 4.0 + small_total_ms + 200.0, abs=0.01)
    assert gc_pause_meter.pause_ms_between(4.0, 9.0) == pytest.approx(150.0, abs=0.001)
    assert gc_pause_meter.pause_ms_between(9.0, 11.0) == pytest.approx(4.0, abs=0.001)
    assert gc_pause_meter.pause_ms_between(26.0, 28.0) == pytest.approx(200.0, abs=0.001)


def test_finalizing_callback_does_not_access_cleared_module_globals(monkeypatch):
    monkeypatch.setattr(gc_pause_meter, "_monotonic", None)
    monkeypatch.setattr(gc_pause_meter, "_state", None)
    gc_pause_meter._on_gc("start", {"generation": 2}, interpreter_finalizing=lambda: True)
    gc_pause_meter._on_gc("stop", {"generation": 2}, interpreter_finalizing=lambda: True)
