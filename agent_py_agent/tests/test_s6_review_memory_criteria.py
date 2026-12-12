"""S6 三路评审裁决：长稳内存判据的证据充分性与同口径基线（T6-06/T6-07/T6-13）。"""
from __future__ import annotations

from agent_py_agent.agent.observability import memory_longevity

MIB = 1024 * 1024


# 函数用途: 生成一组 Linux 波次样本（PSS/RSS 与时间戳）。
def _linux(values, *, start_wave=1, step_seconds=600.0, rss_extra=20 * MIB, timestamps=True):
    return [
        {"wave": start_wave + index, "pss_bytes": value, "rss_bytes": value + rss_extra,
         "timestamp": index * step_seconds if timestamps else None}
        for index, value in enumerate(values)
    ]


# 函数用途: T6-06：只有一个尾波点时 4 倍增长不能判通过，原因写明证据不足。
def test_single_tail_wave_is_not_an_authoritative_pass():
    waves = _linux([100 * MIB, 200 * MIB, 300 * MIB, 400 * MIB])
    verdict = memory_longevity.evaluate_memory_longevity(
        waves, post_drain_sample={"pss_bytes": 90 * MIB, "rss_bytes": 110 * MIB, "timestamp": 2000.0},
        platform="linux")
    assert verdict["passed"] is False
    assert "insufficient_tail_waves" in verdict["reasons"]


# 函数用途: T6-06：缺排空样本、缺时间戳（斜率算不出）都判失败，不能当作"没有泄漏"。
def test_missing_post_drain_or_slope_fails():
    tail = _linux([100 * MIB, 100 * MIB, 101 * MIB], start_wave=4)
    no_drain = memory_longevity.evaluate_memory_longevity(tail, platform="linux")
    assert no_drain["passed"] is False and "missing_post_drain_sample" in no_drain["reasons"]
    assert no_drain["checks"]["post_drain_ok"] is False

    untimed = _linux([100 * MIB, 100 * MIB, 101 * MIB], start_wave=4, timestamps=False)
    verdict = memory_longevity.evaluate_memory_longevity(
        untimed, post_drain_sample={"pss_bytes": 80 * MIB, "rss_bytes": 100 * MIB}, platform="linux")
    assert verdict["passed"] is False and "linux_slope_unavailable" in verdict["reasons"]
    assert verdict["checks"]["slope_ok"] is False


# 函数用途: T6-06：短于外推下限的观测窗只能给非权威结论（10 秒窗内的快速增长不能被当作长稳无泄漏）。
def test_short_window_verdict_is_not_authoritative():
    fast = _linux([1000 * MIB, 1010 * MIB, 1020 * MIB], start_wave=4, step_seconds=5.0)
    verdict = memory_longevity.evaluate_memory_longevity(
        fast, post_drain_sample={"pss_bytes": 900 * MIB, "rss_bytes": 920 * MIB, "timestamp": 11.0},
        platform="linux")
    assert verdict["checks"]["slope_window_short"] is True
    assert verdict["leak_verdict_authoritative"] is False
    assert verdict["checks"]["authoritative_downgrade"] == "slope_window_short"


# 函数用途: T6-13：基线按同口径取值。PSS 口径下用 RSS 标量做斜率参照会放宽容忍度、把 3%/h 漂移判成通过。
def test_typed_baseline_uses_the_same_metric_as_the_waves():
    waves = _linux([100 * MIB, 103 * MIB, 106 * MIB], start_wave=4, step_seconds=3600.0, rss_extra=100 * MIB)
    drain = {"pss_bytes": 90 * MIB, "rss_bytes": 190 * MIB, "timestamp": 7300.0}
    baseline = {"pss_bytes": 100 * MIB, "rss_bytes": 200 * MIB}
    untyped = memory_longevity.evaluate_memory_longevity(
        waves, post_drain_sample=drain, platform="linux", baseline_bytes=200 * MIB)
    assert untyped["checks"]["metric"] == "pss_bytes" and untyped["checks"]["slope_ok"] is True
    typed = memory_longevity.evaluate_memory_longevity(
        waves, post_drain_sample=drain, platform="linux", baseline_sample=baseline)
    assert typed["checks"]["baseline_metric"] == "pss_bytes"
    assert typed["checks"]["slope_ok"] is False and "linux_positive_memory_slope" in typed["reasons"]

    rss_only_baseline = memory_longevity.evaluate_memory_longevity(
        waves, post_drain_sample=drain, platform="linux", baseline_sample={"rss_bytes": 200 * MIB})
    assert rss_only_baseline["checks"]["baseline_metric"] is None
    assert "baseline_bytes" not in rss_only_baseline["checks"]


# 函数用途: T6-07：macOS 换出只有一个有效点时判不可用；基线到第一波的增量也要算进去；标明是全机计数。
def test_darwin_swapouts_need_two_points_and_include_baseline():
    flat = [{"wave": 4 + index, "footprint_bytes": 100 * MIB, "swapouts": None, "timestamp": float(index)}
            for index in range(3)]
    flat[1]["swapouts"] = 7
    one_point = memory_longevity.evaluate_memory_longevity(flat, platform="darwin")
    assert one_point["passed"] is False and "darwin_swapouts_unavailable" in one_point["reasons"]
    assert one_point["checks"]["swapouts_scope"] == "host"

    steady = [{"wave": 4 + index, "footprint_bytes": 100 * MIB, "swapouts": 12, "timestamp": float(index)}
              for index in range(3)]
    grew_before_wave_one = memory_longevity.evaluate_memory_longevity(
        steady, platform="darwin", baseline_sample={"swapouts": 10})
    assert grew_before_wave_one["checks"]["swapouts_delta"] == 2
    assert "darwin_swapouts_increased" in grew_before_wave_one["reasons"]

    single_tail = memory_longevity.evaluate_memory_longevity(steady[:1], platform="darwin")
    assert "insufficient_tail_waves" in single_tail["reasons"]
