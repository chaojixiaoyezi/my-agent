# LLM: S6-2/S6-3/S6-4 单元测试：只用 weakref 证明引用释放（严禁扫 gc.get_objects()），
#   模拟 GIL=0 验证绝不触碰 tracemalloc，mimalloc 基准测试仅走 --dry-run，不启动重负载子进程。
# 模块用途: 回归 ContextEstimateMemo 终态版本栅栏释放、工具循环 finally 清理、跨平台长稳内存判据、
#   诊断附带 platform_memory 以及 opt-in mimalloc A/B 脚本的参数校验与报告渲染。
from __future__ import annotations

import gc
import json
import sys
import tracemalloc
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import _tool_loop_service as tool_loop_service
from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.model.context_estimate_cache import ContextEstimateMemo
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.common import memory_headroom
from agent_py_agent.agent.gateway_parts import background_resource_report as brr
from agent_py_agent.agent.observability import health_metrics, memory_longevity
from scripts.bench import mimalloc_ab_harness as ab_harness

MIB = 1024 * 1024


class _TrackedPayload:
    """支持 weakref 的瞬时占位对象，用来证明释放前后生命周期。"""

    def __init__(self, tag: str) -> None:
        self.tag = tag


# ---------------------------------------------------------------------------
# S6-2: ContextEstimateMemo.release_for_terminal() & version fence
# ---------------------------------------------------------------------------


# 函数用途: 验证终态释放会立即断开投影/内联批对象引用（weakref 实证），即使 memo 本身仍被线程局部持有。
def test_context_estimate_memo_release_drops_cached_objects_with_weakref_proof():
    memo = ContextEstimateMemo()
    projection_obj = _TrackedPayload("prompt-projection")
    batch_obj = _TrackedPayload("inline-batch")
    projection_ref = weakref.ref(projection_obj)
    batch_ref = weakref.ref(batch_obj)

    memo.evaluate("k1", lambda: ("native", 123, {"system": 100, "tools": 23}, "fp-1"))
    memo.remember_prompt_projection(("in-key", "out-key", projection_obj, ()), revision=memo.context_revision())
    memo.remember_prompt_timings({"started_at": 1.0, "assembly_ms": 2.0})
    memo.reserve_inline_headroom(100, 1000, 50, batch_key=batch_obj, call_id="c1")
    del projection_obj, batch_obj
    gc.collect()

    # 释放前：memo 仍强引用投影对象与内联批次对象。
    assert projection_ref() is not None
    assert batch_ref() is not None
    assert memo._last is not None
    assert memo.prompt_projection() is not None
    assert memo.prompt_timings() is not None

    memo.release_for_terminal()
    gc.collect()

    # 释放后：即使 memo 实例仍在作用域中存活，内部缓存引用全部归零。
    assert memo._closed is True
    assert memo._last is None
    assert memo.prompt_projection() is None
    assert memo.prompt_timings() is None
    assert memo._inline_batch is None
    assert memo._inline_pending == {}
    assert projection_ref() is None
    assert batch_ref() is None


# 函数用途: 验证在途 single-flight producer 晚于 release_for_terminal 完成时被版本栅栏拦截，绝不回填 _last。
def test_context_estimate_memo_late_inflight_producer_is_version_fenced(monkeypatch):
    from concurrent.futures import Future

    from agent_py_agent.agent.agent_core.model import context_estimate_cache as cache_mod

    memo = ContextEstimateMemo()
    entered = Event()
    waiter_joined = Event()
    release_compute = Event()
    stale_rev = memo.context_revision()
    compute_calls = 0

    class _ObservedFuture(Future):
        def result(self, timeout=None):
            waiter_joined.set()
            return super().result(timeout)

    monkeypatch.setattr(cache_mod, "Future", _ObservedFuture)

    def slow_compute():
        nonlocal compute_calls
        compute_calls += 1
        entered.set()
        assert release_compute.wait(5)
        return "native", 999, {"late": 999}, "late-fp"

    with ThreadPoolExecutor(max_workers=2) as pool:
        producer_future = pool.submit(memo.evaluate, "k-late", slow_compute)
        assert entered.wait(5)
        waiter_future = pool.submit(memo.evaluate, "k-late", lambda: pytest.fail("waiter must share inflight"))
        try:
            assert waiter_joined.wait(5)
            memo.release_for_terminal()
        finally:
            release_compute.set()
        producer_res = producer_future.result(timeout=5)
        waiter_res = waiter_future.result(timeout=5)

    assert compute_calls == 1
    assert producer_res == ("native", 999, {"late": 999}, "late-fp")
    assert waiter_res == ("native", 999, {"late": 999}, "late-fp")
    # 晚到 producer 完成后必须清理 inflight 且绝不能回填 _last。
    assert memo._last is None
    assert memo._inflight == {}

    # 终态之后的迟到写回全部被栅栏忽略，不会重新留存对象。
    late_obj = _TrackedPayload("late-projection")
    late_ref = weakref.ref(late_obj)
    memo.remember_prompt_projection(("k", "o", late_obj, ()), revision=stale_rev)
    memo.remember_prompt_projection(("k", "o", late_obj, ()), revision=memo.context_revision())
    memo.remember_prompt_timings({"started_at": 2.0, "assembly_ms": 3.0})
    remaining = memo.reserve_inline_headroom(100, 500, 50, batch_key=late_obj, call_id="late-call")
    del late_obj
    gc.collect()

    assert remaining == 400
    assert memo.prompt_projection() is None
    assert memo.prompt_timings() is None
    assert memo._inline_batch is None
    assert memo._inline_pending == {}
    assert late_ref() is None

    # 关闭后再次 evaluate 走无缓存分离计算，不回填 _last 或 _inflight。
    detached = memo.evaluate("k-after", lambda: ("text", 42, {"body": 42}, "after-fp"))
    assert detached == ("text", 42, {"body": 42}, "after-fp")
    assert memo._last is None
    assert memo._inflight == {}

    # 重复释放保持幂等。
    memo.release_for_terminal()
    assert memo._closed is True


# ---------------------------------------------------------------------------
# S6-2: _tool_loop_service finally releases memo without touching recovery state
# ---------------------------------------------------------------------------


def _minimal_loop_params() -> ToolLoopExecuteParams:
    return ToolLoopExecuteParams(
        user_prompt="hello",
        memories=[],
        runtime_injections=[],
        prompt_files=[],
        tool_catalog_section="",
        tool_recommendations_section="",
        tool_context=[],
        effective_on_chunk=None,
        allowed_tools=None,
        write_boundary=None,
        task_attributes=None,
        request_id="req-w2",
        run_id="run-w2",
        task_id="task-w2",
        one_shot_tool_calls=set(),
        executed_tools=["keep_executed_tool"],
        archive_tool_calls=[],
        live_archive_state={"recovery_marker": "preserve-me"},
        tool_ir_history=[{"role": "assistant", "content": "preserve-ir"}],
    )


# 函数用途: 验证 execute_tool_loop 正常收口与异常退出均在 finally 释放 memo，且不清除恢复/归档状态或异常回溯。
@pytest.mark.parametrize("raise_error", [False, True])
def test_tool_loop_finally_releases_memo_and_preserves_recovery_state(monkeypatch, raise_error):
    params = _minimal_loop_params()
    agent = SimpleNamespace(backend=SimpleNamespace(name="fake"), config=SimpleNamespace())
    held_refs: list[weakref.ref] = []

    monkeypatch.setattr(tool_loop_service, "is_interrupted", lambda: False)
    monkeypatch.setattr(tool_loop_service, "_renew_exec_lock_if_held", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        tool_loop_service,
        "_pending_drain_outcome",
        lambda _agent, _params, rounds: (rounds, None, False, ""),
    )

    def populate_memo(memo: ContextEstimateMemo) -> None:
        proj = _TrackedPayload("turn-projection")
        held_refs.append(weakref.ref(proj))
        memo.evaluate("turn-key", lambda: ("native", 77, {"sys": 77}, "fp"))
        memo.remember_prompt_projection(("k", "o", proj, ()), revision=memo.context_revision())
        memo.remember_prompt_timings({"started_at": 1.0, "assembly_ms": 1.0})

    def fake_model_turn(_agent, loop_params, _rounds, repairs):
        populate_memo(loop_params._context_estimate_memo)
        if raise_error:
            raise RuntimeError("simulated provider error")
        return tool_loop_service._ModelTurnOutcome(
            prompt="final-prompt",
            response=ModelResponse(text="done", backend="fake"),
            should_stop=True,
            retry_after_provider_response=False,
            provider_response_repairs=repairs,
            params=loop_params,
        )

    monkeypatch.setattr(tool_loop_service, "_model_turn_or_retry", fake_model_turn)

    if raise_error:
        with pytest.raises(RuntimeError, match="simulated provider error") as caught:
            tool_loop_service.execute_tool_loop(agent, params)
        # 绝不清空上抛异常的 __traceback__。
        assert caught.value.__traceback__ is not None
    else:
        result = tool_loop_service.execute_tool_loop(agent, params)
        assert result.final_response.text == "done"

    gc.collect()
    assert len(held_refs) == 1
    assert held_refs[0]() is None
    assert params._context_estimate_memo._closed is True
    assert params._context_estimate_memo._last is None
    assert params._context_estimate_memo.prompt_projection() is None
    assert params._context_estimate_memo.prompt_timings() is None
    # 持久/恢复相关状态必须完好无损。
    assert params.live_archive_state["recovery_marker"] == "preserve-me"
    assert params.executed_tools == ["keep_executed_tool"]
    assert params.tool_ir_history == [{"role": "assistant", "content": "preserve-ir"}]


# ---------------------------------------------------------------------------
# S6-4: Platform-aware memory longevity criteria & snapshot
# ---------------------------------------------------------------------------


# 函数用途: 验证 macOS 判据在平缓尾波且 swapouts 增量为 0 时通过，步进上升/峰值超幅/换出增长时失败且标非权威。
def test_evaluate_memory_longevity_darwin_criteria():
    flat_waves = [
        {"wave": 1, "footprint_bytes": 80 * MIB, "swapouts": 42, "timestamp": 100.0},
        {"wave": 2, "footprint_bytes": 95 * MIB, "swapouts": 42, "timestamp": 110.0},
        {"wave": 3, "footprint_bytes": 100 * MIB, "swapouts": 42, "timestamp": 120.0},
        {"wave": 4, "footprint_bytes": 100 * MIB, "swapouts": 42, "timestamp": 130.0},
        {"wave": 5, "footprint_bytes": 104 * MIB, "swapouts": 42, "timestamp": 140.0},
        {"wave": 6, "footprint_bytes": 103 * MIB, "swapouts": 42, "timestamp": 150.0},
    ]
    verdict = memory_longevity.evaluate_memory_longevity(flat_waves, platform="darwin")
    assert verdict["passed"] is True
    assert verdict["platform"] == "darwin"
    assert verdict["criteria_mode"] == "macos_footprint_trend_only"
    assert verdict["leak_verdict_authoritative"] is False
    assert verdict["checks"]["swapouts_delta"] == 0
    assert verdict["reasons"] == []

    # 尾波步进抬升超过 10% -> 失败。
    rising_waves = [
        {"wave": 4, "footprint_bytes": 100 * MIB, "swapouts": 10, "timestamp": 100.0},
        {"wave": 5, "footprint_bytes": 108 * MIB, "swapouts": 10, "timestamp": 110.0},
        {"wave": 6, "footprint_bytes": 116 * MIB, "swapouts": 10, "timestamp": 120.0},
    ]
    rising_verdict = memory_longevity.evaluate_memory_longevity(rising_waves, platform="darwin")
    assert rising_verdict["passed"] is False
    assert rising_verdict["leak_verdict_authoritative"] is False
    assert "darwin_footprint_step_rise" in rising_verdict["reasons"]

    # 尾波单点尖峰超幅 -> 失败。
    spike_waves = [
        {"wave": 4, "footprint_bytes": 100 * MIB, "swapouts": 10, "timestamp": 100.0},
        {"wave": 5, "footprint_bytes": 125 * MIB, "swapouts": 10, "timestamp": 110.0},
        {"wave": 6, "footprint_bytes": 102 * MIB, "swapouts": 10, "timestamp": 120.0},
    ]
    spike_verdict = memory_longevity.evaluate_memory_longevity(spike_waves, platform="darwin")
    assert spike_verdict["passed"] is False
    assert "darwin_footprint_peak_spread" in spike_verdict["reasons"]

    # swapouts 增长 -> 失败。
    swapped_waves = [
        {"wave": 4, "footprint_bytes": 100 * MIB, "swapouts": 10, "timestamp": 100.0},
        {"wave": 5, "footprint_bytes": 100 * MIB, "swapouts": 10, "timestamp": 110.0},
        {"wave": 6, "footprint_bytes": 100 * MIB, "swapouts": 12, "timestamp": 120.0},
    ]
    swapped_verdict = memory_longevity.evaluate_memory_longevity(swapped_waves, platform="darwin")
    assert swapped_verdict["passed"] is False
    assert swapped_verdict["checks"]["swapouts_delta"] == 2
    assert "darwin_swapouts_increased" in swapped_verdict["reasons"]


# 函数用途: 验证 Linux 判据优先 PSS（回退 RSS）、校验 ±5% 平台期、排空回落与每小时斜率且标权威。
def test_evaluate_memory_longevity_linux_criteria():
    healthy_waves = [
        memory_longevity.MemoryWaveSample(1, "linux", 70 * MIB, 90 * MIB, 75 * MIB, None, 1000, 0.0),
        memory_longevity.MemoryWaveSample(2, "linux", 85 * MIB, 110 * MIB, 95 * MIB, None, 1000, 600.0),
        memory_longevity.MemoryWaveSample(3, "linux", 90 * MIB, 120 * MIB, 100 * MIB, None, 1000, 1200.0),
        memory_longevity.MemoryWaveSample(4, "linux", 92 * MIB, 122 * MIB, 100 * MIB, None, 1000, 1800.0),
        memory_longevity.MemoryWaveSample(5, "linux", 94 * MIB, 125 * MIB, 102 * MIB, None, 1000, 2400.0),
        memory_longevity.MemoryWaveSample(6, "linux", 91 * MIB, 121 * MIB, 100 * MIB, None, 1000, 3000.0),
    ]
    post_drain = memory_longevity.MemoryWaveSample(7, "linux", 60 * MIB, 85 * MIB, 72 * MIB, None, 900, 3100.0)
    verdict = memory_longevity.evaluate_memory_longevity(
        healthy_waves,
        post_drain_sample=post_drain,
        platform="linux",
        baseline_bytes=68 * MIB,
    )
    assert verdict["passed"] is True
    assert verdict["platform"] == "linux"
    assert verdict["criteria_mode"] == "linux_rss_pss_authoritative"
    assert verdict["leak_verdict_authoritative"] is True
    assert verdict["checks"]["metric"] == "pss_bytes"
    assert verdict["checks"]["post_drain_ok"] is True
    assert verdict["checks"]["slope_ok"] is True
    assert verdict["reasons"] == []

    # PSS 缺失时自动回退 RSS。
    rss_only_waves = [
        {"wave": 4, "rss_bytes": 100 * MIB, "pss_bytes": None, "timestamp": 0.0},
        {"wave": 5, "rss_bytes": 102 * MIB, "pss_bytes": None, "timestamp": 600.0},
        {"wave": 6, "rss_bytes": 100 * MIB, "pss_bytes": None, "timestamp": 1200.0},
    ]
    rss_verdict = memory_longevity.evaluate_memory_longevity(
        rss_only_waves,
        post_drain_sample={"rss_bytes": 80 * MIB, "pss_bytes": None, "timestamp": 1260.0},
        platform="linux",
    )
    assert rss_verdict["passed"] is True
    assert rss_verdict["checks"]["metric"] == "rss_bytes"

    # 尾波偏离超过 ±5% -> 失败。
    drift_waves = [
        {"wave": 4, "pss_bytes": 100 * MIB, "rss_bytes": 120 * MIB, "timestamp": 0.0},
        {"wave": 5, "pss_bytes": 100 * MIB, "rss_bytes": 120 * MIB, "timestamp": 600.0},
        {"wave": 6, "pss_bytes": 108 * MIB, "rss_bytes": 128 * MIB, "timestamp": 1200.0},
    ]
    drift_verdict = memory_longevity.evaluate_memory_longevity(drift_waves, platform="linux")
    assert drift_verdict["passed"] is False
    assert "linux_tail_plateau_exceeded" in drift_verdict["reasons"]

    # 排空后未低于峰值 -> 失败。
    no_drop_verdict = memory_longevity.evaluate_memory_longevity(
        healthy_waves,
        post_drain_sample={"pss_bytes": 102 * MIB, "rss_bytes": 125 * MIB, "timestamp": 3100.0},
        platform="linux",
    )
    assert no_drop_verdict["passed"] is False
    assert "linux_post_drain_did_not_drop" in no_drop_verdict["reasons"]

    # 即使尾波偏差在 ±5% 内，2 小时内以 +4%/h 持续单调抬升也必须被斜率判据抓出。
    slow_leak_waves = [
        {"wave": 4, "pss_bytes": 100 * MIB, "timestamp": 0.0},
        {"wave": 5, "pss_bytes": 104 * MIB, "timestamp": 3600.0},
        {"wave": 6, "pss_bytes": 108 * MIB, "timestamp": 7200.0},
    ]
    slope_verdict = memory_longevity.evaluate_memory_longevity(slow_leak_waves, platform="linux")
    assert slope_verdict["passed"] is False
    assert slope_verdict["checks"]["plateau_ok"] is True
    assert slope_verdict["checks"]["slope_ok"] is False
    assert "linux_positive_memory_slope" in slope_verdict["reasons"]


# 函数用途: 验证空样本与未支持平台均安全返回结构化失败结论。
def test_evaluate_memory_longevity_empty_and_unsupported():
    empty = memory_longevity.evaluate_memory_longevity([], platform="linux")
    assert empty["passed"] is False
    assert empty["reasons"] == ["no_wave_samples"]

    unsupported = memory_longevity.evaluate_memory_longevity(
        [{"wave": 1, "rss_bytes": 10 * MIB, "timestamp": 1.0}],
        platform="win32",
    )
    assert unsupported["passed"] is False
    assert unsupported["criteria_mode"] == "unsupported_platform"
    assert unsupported["leak_verdict_authoritative"] is False
    assert unsupported["reasons"] == ["unsupported_platform"]


# 函数用途: 验证 collect_platform_memory_snapshot 在模拟 GIL=0 下绝不调用 tracemalloc 且不注册健康 provider。
def test_platform_memory_snapshot_is_free_threaded_safe_and_unregistered(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("tracemalloc must never be called")

    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    for attr in ("start", "stop", "is_tracing", "take_snapshot", "get_traced_memory"):
        monkeypatch.setattr(tracemalloc, attr, forbidden)

    monkeypatch.setattr(
        memory_headroom,
        "read_memory_sample",
        lambda: {
            "available_bytes": 8 * 1024 * MIB,
            "total_bytes": 16 * 1024 * MIB,
            "footprint_bytes": 128 * MIB,
            "swapouts": 7,
            "source": "stub_sample",
            "error": "",
        },
    )
    monkeypatch.setattr(
        memory_headroom,
        "read_process_memory_detail",
        lambda: {
            "rss_bytes": 150 * MIB,
            "pss_bytes": 140 * MIB,
            "footprint_bytes": None,
            "source": "stub_detail",
            "error": "",
        },
    )

    snap = memory_longevity.collect_platform_memory_snapshot(wave=2)
    assert snap["wave"] == 2
    assert snap["footprint_bytes"] == 128 * MIB
    assert snap["rss_bytes"] == 150 * MIB
    assert snap["pss_bytes"] == 140 * MIB
    assert snap["swapouts"] == 7
    assert len(snap["gc_counts"]) == 3
    # OPUS MAX2 修正项 2：memory_longevity 不注册任何 health_metrics provider。
    assert health_metrics.health_provider_snapshot("memory_longevity") == {}
    assert "memory_longevity" not in health_metrics.health_provider_snapshot("caches")


# ---------------------------------------------------------------------------
# S6-4: background_resource_report.collect_runtime_memory_diagnostics wiring
# ---------------------------------------------------------------------------


# 函数用途: 验证 collect_runtime_memory_diagnostics 在 GIL=1 与 GIL=0 两条路径都暴露 platform_memory 且容错不破既有键。
@pytest.mark.parametrize("gil_enabled", [True, False])
def test_collect_runtime_memory_diagnostics_includes_platform_memory(monkeypatch, gil_enabled):
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: gil_enabled, raising=False)
    if not gil_enabled:
        monkeypatch.setattr(
            tracemalloc,
            "is_tracing",
            lambda: (_ for _ in ()).throw(AssertionError("tracemalloc called under GIL=0")),
        )
    else:
        monkeypatch.setattr(tracemalloc, "is_tracing", lambda: False)

    fake_snap = {
        "wave": 0,
        "platform": "linux",
        "criteria_mode": "linux_rss_pss_authoritative",
        "leak_verdict_authoritative": True,
        "footprint_bytes": 64 * MIB,
        "rss_bytes": 96 * MIB,
        "pss_bytes": 88 * MIB,
        "swapouts": None,
    }
    monkeypatch.setattr(memory_longevity, "collect_platform_memory_snapshot", lambda **_: dict(fake_snap))

    report = brr.collect_runtime_memory_diagnostics(include_tracemalloc=False)
    assert "rss_peak_bytes" in report
    assert len(report["gc_counts"]) == 3
    assert report["platform_memory"] == fake_snap
    if not gil_enabled:
        assert report["tracemalloc_scope"] == "unavailable_free_threaded"

    # 快照异常时优雅回退，不破坏既有诊断字段。
    monkeypatch.setattr(
        memory_longevity,
        "collect_platform_memory_snapshot",
        lambda **_: (_ for _ in ()).throw(RuntimeError("probe failed")),
    )
    fallback_report = brr.collect_runtime_memory_diagnostics(include_tracemalloc=False)
    assert "rss_peak_bytes" in fallback_report
    assert fallback_report["platform_memory"]["criteria_mode"] == "error"
    assert fallback_report["platform_memory"]["error"] == "RuntimeError"


# ---------------------------------------------------------------------------
# S6-3: scripts/bench/mimalloc_ab_harness.py (--dry-run only!)
# ---------------------------------------------------------------------------


# 函数用途: 验证 mimalloc A/B 基准脚本拒绝 MIMALLOC_PURGE_DELAY=-1，隔离环境变量并在 dry-run 下生成完整报告。
def test_mimalloc_ab_harness_dry_run_isolation_and_neg1_refusal(tmp_path: Path, capsys):
    # 直接校验拒绝 -1（以及任意负值）。
    with pytest.raises(ValueError, match="MIMALLOC_PURGE_DELAY=-1"):
        ab_harness.validate_candidate_env({"MIMALLOC_PURGE_DELAY": "-1"})
    with pytest.raises(ValueError, match="MIMALLOC_PURGE_DELAY=-1"):
        ab_harness.parse_extra_profile("bad:MIMALLOC_PURGE_DELAY=-1")

    # CLI --purge-delay -1 返回非零退出码并输出明确拒绝信息。
    rc_neg = ab_harness.main(["--dry-run", "--purge-delay", "-1"])
    captured = capsys.readouterr()
    assert rc_neg == 2
    assert "MIMALLOC_PURGE_DELAY=-1" in captured.err

    # 子进程环境构造剥离宿主 MIMALLOC_* 并强制使用临时 HOME，不碰 ~/.my-agent。
    isolated_home = tmp_path / "child-home"
    fake_host_env = {
        "PATH": "/usr/bin",
        "HOME": "/Users/real-user",
        "MY_AGENT_HOME": "/Users/real-user/.my-agent",
        "MIMALLOC_PURGE_DELAY": "999",
        "MIMALLOC_ABANDONED_PAGE_PURGE": "1",
    }
    baseline_env = ab_harness.build_isolated_child_env(isolated_home, {}, base_env=fake_host_env)
    assert baseline_env["HOME"] == str(isolated_home)
    assert baseline_env["MY_AGENT_HOME"] == str(isolated_home / ".my-agent")
    assert all(not key.startswith("MIMALLOC_") for key in baseline_env)

    delay0_env = ab_harness.build_isolated_child_env(
        isolated_home,
        {"MIMALLOC_PURGE_DELAY": "0"},
        base_env=fake_host_env,
    )
    assert delay0_env["MIMALLOC_PURGE_DELAY"] == "0"
    assert "MIMALLOC_ABANDONED_PAGE_PURGE" not in delay0_env

    # --dry-run 生成 JSON 与 Markdown 报告，不启动真实子进程。
    json_out = tmp_path / "mimalloc_ab.json"
    md_out = tmp_path / "mimalloc_ab.md"
    rc = ab_harness.main(
        [
            "--dry-run",
            "--waves",
            "2",
            "--objects",
            "100",
            "--output",
            str(json_out),
            "--markdown-output",
            str(md_out),
        ]
    )
    assert rc == 0
    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["dry_run"] is True
    assert report["config"]["waves"] == 2
    assert report["config"]["objects"] == 100
    profile_names = [row["profile"] for row in report["results"]]
    assert profile_names == [
        "baseline",
        "purge_delay_0",
        "purge_delay_10",
        "purge_delay_100",
        "abandoned_purge",
    ]
    md_text = md_out.read_text(encoding="utf-8")
    assert "mimalloc Opt-In A/B Benchmark Report" in md_text
    assert "`baseline`" in md_text
    assert "`purge_delay_0`" in md_text
    assert "`abandoned_purge`" in md_text

    # 校验执行态 Markdown 表格渲染。
    exec_md = ab_harness.render_markdown_report(
        {
            "dry_run": False,
            "platform": "linux",
            "python_version": "3.14.0",
            "gil_enabled": False,
            "config": {"waves": 6, "objects": 2000, "object_bytes": 4096, "threads": 4},
            "results": [
                {
                    "profile": "baseline",
                    "env_overrides": {},
                    "ok": True,
                    "post_drain": {"pss_bytes": 64 * MIB},
                    "rusage": {
                        "user_time_seconds": 0.42,
                        "sys_time_seconds": 0.08,
                        "minor_page_faults": 1200,
                        "major_page_faults": 0,
                    },
                    "evaluation": {
                        "passed": True,
                        "criteria_mode": "linux_rss_pss_authoritative",
                        "leak_verdict_authoritative": True,
                        "checks": {"metric": "pss_bytes", "peak_bytes": 96 * MIB},
                        "reasons": [],
                    },
                }
            ],
        }
    )
    assert "`PASS`" in exec_md
    assert "96.00 MiB" in exec_md
    assert "64.00 MiB" in exec_md
    assert "1200/0" in exec_md
