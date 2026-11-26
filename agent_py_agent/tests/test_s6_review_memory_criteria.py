"""S6 三路评审裁决：长稳内存判据的证据充分性与同口径基线（T6-06/T6-07/T6-13），mimalloc A/B 脚本（T6-08/T6-24）。"""
from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.observability import memory_longevity
from scripts.bench import mimalloc_ab_harness as ab_harness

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


# 函数用途: T6-08a/T6-24：活峰值在对象存活时采样；对象数按 divmod 精确分配，少于线程数时不多分配。
def test_wave_samples_live_peak_and_allocates_exact_objects(monkeypatch):
    seen, freed = [], []

    # 类用途: 记录缓冲区何时被释放的 bytearray。
    class _Tracked(bytearray):
        # 函数用途: 缓冲区释放时计数。
        def __del__(self):
            freed.append(1)

    # 函数用途: 计数分配并返回可追踪释放的缓冲区。
    def counting_bytearray(size):
        seen.append(size)
        return _Tracked(size)

    monkeypatch.setattr(ab_harness, "bytearray", counting_bytearray, raising=False)
    live_marker = {}

    # 函数用途: 采样时记下已分配与已释放的缓冲区数。
    def sample_live():
        live_marker.update(allocated=len(seen), freed=len(freed))
        return {"wave": 1, "live": True}

    result = ab_harness._run_synthetic_wave(2, 64, 4, sample_live=sample_live)
    assert result == {"wave": 1, "live": True}
    assert len(seen) == 2
    assert live_marker == {"allocated": 2, "freed": 0}


# 函数用途: T6-08b：设置了 purge delay 的候选排空静置不短于延迟的 3 倍；默认静置长于 0.1 秒。
def test_drain_sleep_outlasts_purge_delay():
    assert ab_harness.DEFAULT_DRAIN_SLEEP_SECONDS > 0.1
    assert ab_harness._effective_drain_sleep(0.05, {"MIMALLOC_PURGE_DELAY": "100"}) == pytest.approx(0.3)
    assert ab_harness._effective_drain_sleep(0.5, {}) == 0.5


# 函数用途: T6-08c：候选只接受 MIMALLOC_*；小写 purge delay=-1 同样拒绝；隔离键不能被候选覆盖。
def test_candidate_env_is_mimalloc_only_and_cannot_escape_isolation(tmp_path):
    with pytest.raises(ValueError):
        ab_harness.parse_extra_profile("x:HOME=/Users/someone")
    with pytest.raises(ValueError):
        ab_harness.parse_extra_profile("x:mimalloc_purge_delay=-1")
    env = ab_harness.build_isolated_child_env(
        tmp_path, {"MIMALLOC_PURGE_DELAY": "10", "HOME": "/elsewhere", "PYTHONDONTWRITEBYTECODE": ""},
        base_env={})
    assert env["HOME"] == str(tmp_path) and env["MY_AGENT_HOME"] == str(tmp_path / ".my-agent")
    assert env["PYTHONDONTWRITEBYTECODE"] == "1" and env["MIMALLOC_PURGE_DELAY"] == "10"


# 函数用途: T6-08d/e：单个候选超时或输出无效只记一行失败，其余候选照常；有失败时整体非零退出；-X gil 透传。
def test_profile_failures_are_rows_and_exit_nonzero(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        profile = cmd[cmd.index("--worker-profile") + 1]
        if profile == "baseline":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"profile": "baseline"}), stderr="")
        if profile == "purge_delay_0":
            raise subprocess.TimeoutExpired(cmd, 1.0)
        return SimpleNamespace(returncode=0, stdout="not json", stderr="boom")

    monkeypatch.setattr(ab_harness.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "_xoptions", {**getattr(sys, "_xoptions", {}), "gil": "0"})
    out = tmp_path / "report.json"
    rc = ab_harness.main(["--profiles", "baseline,purge_delay_0,purge_delay_10", "--output", str(out)])
    assert rc == 1
    rows = {row["profile"]: row for row in json.loads(out.read_text())["results"]}
    assert rows["baseline"]["ok"] is True
    assert rows["purge_delay_0"]["error"] == "worker_timeout"
    assert rows["purge_delay_10"]["error"] == "worker_output_invalid"
    assert all(cmd[1:3] == ["-X", "gil=0"] for cmd in calls)


# 函数用途: T6-08e：报告对 mimalloc 不生效的候选给出明确告警。
def test_report_warns_when_mimalloc_is_inactive():
    report = {"dry_run": False, "results": [
        {"profile": "baseline", "ok": True, "mimalloc_active": False, "evaluation": {}, "env_overrides": {}},
    ]}
    assert "mimalloc is not the active allocator for baseline" in ab_harness.render_markdown_report(report)
