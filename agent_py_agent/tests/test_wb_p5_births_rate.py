"""WB-P5 #11a：线程出生速率对多个读方幂等。

旧实现每次读都把“上次读数”换成本次，紧挨着的第二个读方拿到 None 或几毫秒窗口的速率。
现在读方按尾随窗口取样：同一时刻的多次读取结果相同，样本数有上界。时钟替身换的是模块导入时绑定的 _monotonic。
"""
from __future__ import annotations

from agent_py_agent.agent.observability import health_metrics as hm


def test_back_to_back_status_readers_see_the_same_birth_rate(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(hm, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(hm, "THREAD_BIRTH_RATE", hm._RateWindow())
    started = hm.thread_snapshot()["started_total"]
    monkeypatch.setattr(hm.THREAD_STARTS, "snapshot", lambda: {"": started})

    assert hm.thread_snapshot()["births_per_minute"] is None
    clock[0] = 1010.0
    first = hm.thread_snapshot()["births_per_minute"]
    second = hm.thread_snapshot()["births_per_minute"]
    assert first == second == 0.0


def test_rate_window_is_reader_idempotent_and_bounded(monkeypatch):
    clock = [500.0]
    monkeypatch.setattr(hm, "_monotonic", lambda: clock[0])
    window = hm._RateWindow()
    assert window.rate_per_minute(100) is None
    clock[0] = 530.0
    assert window.rate_per_minute(130) == window.rate_per_minute(130) == 60.0
    clock[0] = 530.4                     # 同一取样间隔内：不新增样本，仍以 500 s 的样本为起点
    assert window.rate_per_minute(130) == round(30 * 60.0 / 30.4, 2)

    total = 130
    for _ in range(600):                 # 每秒读 3 次、每秒出生 2 个，持续 10 分钟
        clock[0] += 1.0
        total += 2
        rates = {window.rate_per_minute(total) for _reader in range(3)}
        assert len(rates) == 1
    assert rates == {120.0}
    assert len(window._samples) <= hm._BIRTH_RATE_WINDOW_SECONDS / hm._BIRTH_RATE_SAMPLE_INTERVAL_SECONDS + 2
