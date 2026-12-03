from __future__ import annotations

"""首 token 估计的最小样本、固定去极值、窗口与回退行为。"""

from statistics import mean

import pytest

from agent_py_agent.agent.agent_core.model.call_monitor import (
    FirstTokenTimeoutOptions,
    FirstTokenTimeoutParams,
    estimate_first_token_timeout,
)
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFirstTokenParams,
    ModelCallLedger,
    ModelCallLedgerContext,
    ModelCallStartedParams,
)

# ---------------------------------------------------------------- helpers

def _probe_ledger(tokens: int, latencies: list[float]) -> ModelCallLedger:
    """构造某 probe token 点的 N 条样本: started 时点 0, first_token 时点=latency,
    使 first_token_latency_seconds == latency(可控时钟, 可注入任意时延)。"""
    times: list[float] = []
    for latency in latencies:
        times.extend([0.0, latency])
    state = {"i": 0}

    def now() -> float:
        value = times[state["i"]]
        state["i"] += 1
        return value

    ledger = ModelCallLedger(context=ModelCallLedgerContext(now=now))
    for idx, latency in enumerate(latencies):
        call_id = f"probe-{tokens}-{idx}"
        ledger.started(
            ModelCallStartedParams(
                call_id=call_id,
                backend="test",
                model="m",
                input_tokens=tokens,
                is_probe=True,
            )
        )
        ledger.first_token(
            ModelCallFirstTokenParams(call_id=call_id, output_tokens_seen=1)
        )
    return ledger


def _estimate(ledger: ModelCallLedger, **options_kw) -> object:
    return estimate_first_token_timeout(
        FirstTokenTimeoutParams(
            input_tokens=1000,
            ledger=ledger,
            options=FirstTokenTimeoutOptions(**options_kw),
        )
    )


def _merge(*ledgers: ModelCallLedger) -> ModelCallLedger:
    """把多个 probe ledger 的记录合并进一个 ledger(同源 now 序列无冲突:
    各 ledger 时钟独立, 合并后 estimate 只读 records 不消耗时钟)。"""
    merged = ModelCallLedger()
    merged._records = [r for ledger in ledgers for r in ledger.records()]  # type: ignore[attr-defined]
    merged._rebuild_index()  # type: ignore[attr-defined]
    return merged


# ---------------------------------------------------------------- 1. 最小样本数

def test_min_samples_insufficient_falls_back_to_fixed_rate() -> None:
    """每点 1 条样本(< min_samples=2) -> 回退 fixed-rate 估计(source 证据)。"""
    ledger = _merge(_probe_ledger(5000, [5.0]), _probe_ledger(10000, [8.0]))
    est = _estimate(ledger)
    assert est.source == "estimated_rate"  # 回退证据: 不用 probe


def test_min_samples_met_uses_probe() -> None:
    """每点 2 条样本(= min_samples) -> probe 估计生效, source 带样本数。"""
    ledger = _merge(
        _probe_ledger(5000, [5.0, 5.5]),
        _probe_ledger(10000, [8.0, 8.5]),
    )
    est = _estimate(ledger)
    assert est.source.startswith("probe_")
    assert est.source.endswith("_n2")  # 窗口样本数证据


# ---------------------------------------------------------------- 2. 异常值去极值

def test_outlier_trim_ignores_extreme_latency() -> None:
    low = [5.0, 6.0]
    high = [8.0, 9.0, 100.0]
    est = _estimate(_merge(_probe_ledger(5000, low), _probe_ledger(10000, high)))
    untrimmed_prefill_seconds = (mean(high) - mean(low)) * (1000 / 5000)

    assert est.source.startswith("probe_")
    assert est.prefill_seconds == pytest.approx(0.7)
    assert est.prefill_seconds < untrimmed_prefill_seconds


# ---------------------------------------------------------------- 3. 滑窗上限

def test_window_limits_to_recent_samples() -> None:
    # 高侧在窗内也有极值，去极值无法掩盖陈旧的第六条样本意外混入。
    ledger = _merge(
        _probe_ledger(5000, [50.0, 5.0, 5.2, 5.4, 5.6, 5.8]),
        _probe_ledger(10000, [80.0, 8.0, 8.2, 8.4, 8.6, 100.0]),
    )
    est = _estimate(ledger, probe_window_samples=5)

    assert est.source.endswith("_n5")
    assert est.prefill_seconds == pytest.approx(0.6)


def test_asymmetric_window_counts_independent() -> None:
    """两侧窗口独立计数: low 2 条 + high 4 条 -> source 用 min=2(不对称安全)。"""
    ledger = _merge(
        _probe_ledger(5000, [5.0, 5.5]),  # 2 条(>= min_samples=2)
        _probe_ledger(10000, [8.0, 8.1, 8.2, 8.3]),  # 4 条
    )
    est = _estimate(ledger)
    assert est.source.startswith("probe_")
    assert est.source.endswith("_n2")  # min(2, 4) = 2, 两侧独立取窗


# ---------------------------------------------------------------- 4. 配置边界

def test_clamp_boundary_min_gt_max() -> None:
    """min>max 配置边界 -> clamp 后 max=min, timeout 不低于 min。"""
    ledger = _merge(_probe_ledger(5000, [5.0]), _probe_ledger(10000, [8.0]))
    est = _estimate(
        ledger,
        min_timeout_seconds=100.0,
        max_timeout_seconds=10.0,
        probe_min_samples=1,  # 单样本也放行(边界用例专注 clamp)
    )
    assert est.timeout_seconds >= 100.0  # max 被抬到 min


def test_zero_min_samples_clamped_to_one() -> None:
    """min_samples=0 配置边界 -> 钳到 1(不因 0 样本数判定失效)。"""
    ledger = _merge(_probe_ledger(5000, [5.0]), _probe_ledger(10000, [8.0]))
    est = _estimate(ledger, probe_min_samples=0)
    assert est.source.startswith("probe_")  # 0 -> 钳 1, 单样本可用
