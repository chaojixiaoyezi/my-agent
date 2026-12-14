"""流式首事件超时守卫回归测试（2026-12-07 真机：31.6 万 token 快模型首包卡死 3168 秒）。

覆盖：
  1. model_first_event_timeout_max_seconds 的 YAML / AgentConfig / 参数中心 / TUNABLE_KEYS 接线；
  2. 生产回归：316,210 token 首包预算 ≤ 360 秒，first_event 超时经 provider_transient_auto_resume 自动恢复；
  3. 设 0 退回 dynamic_timeout_max；同模型实测慢首包按实测速度上调；尚无成功样本的慢模型在首事件超时后
     逐次翻倍首包预算（受上限夹取），不会每次重试都按同一个偏短预算超时；
  4. 同模型实测快（含高缓存命中）保留冷预填充下限且远低于 360 秒；
  5. model_queue_wait_seconds 仍在上限之外另加；辅助调用继承同一上限；
  6. 流式超时与自动重试打结构化 WARNING，且不含 URL 路径/查询串、提示词与凭据；
  7. tool_shell_timeout / request_timeout / model_call_max_seconds / dynamic_timeout_max 默认值不变。
"""
from __future__ import annotations

import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume
from agent_py_agent.agent.agent_core.model.call_monitor import (
    FirstTokenTimeoutOptions,
    FirstTokenTimeoutParams,
    estimate_first_token_timeout,
    is_cache_suspected,
)
from agent_py_agent.agent.agent_core.model.call_runtime import (
    effective_model_request_timeout_seconds,
    first_token_timeout_options,
)
from agent_py_agent.agent.backends import gateway_helpers
from agent_py_agent.agent.backends.errors import ProviderTimeoutError
from agent_py_agent.agent.backends.gateway_helpers import GatewayRequest, post_stream_iter
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFinishParams,
    ModelCallFirstTokenParams,
    ModelCallLedger,
    ModelCallLedgerContext,
    ModelCallStartedParams,
    ModelCallTimeoutParams,
)
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.config_io import load_simple_yaml
from agent_py_agent.agent.settings.parameter_registry import (
    SAFETY_FREE,
    applied_value,
    applied_value_with,
    parameter_registry,
    search_parameters,
)
from agent_py_agent.agent.settings.user_config_capability import TUNABLE_KEYS, packaged_config_path

KEY = "model_first_event_timeout_max_seconds"
PROD_INPUT_TOKENS = 316_210
MODEL = "fast-stream-model"
_GATEWAY_LOGGER = "agent_py_agent.agent.backends.gateway_helpers"
_RESUME_LOGGER = "agent_py_agent.agent.agent_core.provider_transient_auto_resume"
_SECRET_URL = "https://user:sk-live-SECRET@api.example.test/v1/chat/completions?api_key=QUERY-SECRET"


class _Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def now(self) -> float:
        return self.value


# 函数用途: 构造只带超时相关字段的生产口径代理（与随包 YAML 同值），可按用例覆盖。
def _agent(*, model: str = MODEL, ledger: ModelCallLedger | None = None, **overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "model_name": model,
        "request_timeout": 240,
        "dynamic_timeout_min": 30,
        "dynamic_timeout_max": 10800,
        "estimated_output_tokens_per_second": 20.0,
        "model_queue_wait_seconds": 0.0,
        KEY: 360,
        "max_tokens": 8192,
    }
    values.update(overrides)
    agent = SimpleNamespace(backend=None, config=SimpleNamespace(**values))
    if ledger is not None:
        agent._model_call_ledger = ledger
    return agent


# 函数用途: 按运行时同一顺序往账本写一条真实首包样本：开始前用当时账本估算，首包时按该估算判缓存疑似
#   （与 start_model_call_record / record_model_call_first_token 同口径），可带供应商报告的缓存命中量。
def _sample(
    ledger: ModelCallLedger,
    clock: _Clock,
    *,
    index: int,
    input_tokens: int,
    ttft: float,
    cached: int = 0,
    model: str = MODEL,
    finish: bool = True,
    options: FirstTokenTimeoutOptions | None = None,
) -> None:
    estimate = estimate_first_token_timeout(FirstTokenTimeoutParams(
        input_tokens=input_tokens, ledger=ledger, options=options or first_token_timeout_options(_agent()),
        model=model))
    call_id = f"{model}-call-{index}"
    ledger.started(ModelCallStartedParams(call_id=call_id, backend="test", model=model, input_tokens=input_tokens))
    clock.value += ttft
    ledger.first_token(ModelCallFirstTokenParams(
        call_id=call_id,
        cache_suspected=is_cache_suspected(
            input_tokens=input_tokens, first_token_latency_seconds=ttft, estimate=estimate),
    ))
    if finish:
        clock.value += 1.0
        ledger.finished(ModelCallFinishParams(
            call_id=call_id, output_tokens=10, input_tokens=input_tokens, cached_input_tokens=cached,
            provider_usage_reported=cached > 0,
        ))
    clock.value += 5.0


def _ledger_with(samples: list[dict[str, object]]) -> ModelCallLedger:
    clock = _Clock()
    ledger = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    for index, sample in enumerate(samples):
        _sample(ledger, clock, index=index, **sample)  # type: ignore[arg-type]
    return ledger


def _estimate(agent: SimpleNamespace, input_tokens: int, *, ledger: ModelCallLedger | None = None):
    return estimate_first_token_timeout(FirstTokenTimeoutParams(
        input_tokens=input_tokens,
        ledger=ledger if ledger is not None else ModelCallLedger(),
        options=first_token_timeout_options(agent),
        model=agent.config.model_name,
    ))


# ---------------------------------------------------------------- 1. 配置接线


def test_first_event_cap_wired_through_yaml_config_registry_and_tunable_keys(tmp_path) -> None:
    assert load_simple_yaml(packaged_config_path())[KEY] == 360
    assert load_config(packaged_config_path()).model_first_event_timeout_max_seconds == 360
    assert AgentConfig().model_first_event_timeout_max_seconds == 360
    assert AgentConfig(model_first_event_timeout_max_seconds=0).model_first_event_timeout_max_seconds == 0
    with pytest.raises(ValueError, match=KEY):
        AgentConfig(model_first_event_timeout_max_seconds=-1)
    with pytest.raises(ValueError, match=KEY):
        AgentConfig(model_first_event_timeout_max_seconds=True)

    spec = parameter_registry()[KEY]
    assert spec.default == 360 and spec.value_type == "int"
    assert spec.category == "模型请求" and spec.safety == SAFETY_FREE
    assert spec.writable is True and spec.user_editable is True and spec.tier == "advanced"
    assert spec.unit == "秒" and spec.range == "≥0"
    assert spec.reader == "agent/agent_core/model/call_runtime"
    assert "TTFT" in spec.description and "dynamic_timeout_max" in spec.description
    assert any(item.key == KEY for item in search_parameters(KEY))
    assert applied_value(KEY, AgentConfig(model_first_event_timeout_max_seconds=600))[0] == 600
    assert applied_value_with(KEY, "0", AgentConfig())[0] == 0

    tunable = TUNABLE_KEYS[KEY]
    assert tunable.validate("0") == (True, "", 0)
    assert tunable.validate("900") == (True, "", 900)
    assert tunable.validate("-1")[0] is False
    assert tunable.validate("1.5")[0] is False
    assert tunable.validate(True)[0] is False

    user_cfg = tmp_path / "user.yaml"
    user_cfg.write_text(f"{KEY}: 0\n", encoding="utf-8")
    assert load_config(user_cfg).model_first_event_timeout_max_seconds == 0


def test_unrelated_timeout_defaults_stay_untouched() -> None:
    packaged = load_config(packaged_config_path())
    defaults = AgentConfig()
    for key, value in (("tool_shell_timeout", 240), ("request_timeout", 240),
                       ("model_call_max_seconds", 900), ("dynamic_timeout_max", 10800),
                       ("dynamic_timeout_min", 30)):
        assert getattr(defaults, key) == value
        assert getattr(packaged, key) == value


# ---------------------------------------------------------------- 2. 上限与生产回归


def test_cap_clamps_first_event_options_and_zero_restores_dynamic_max() -> None:
    assert first_token_timeout_options(_agent()).max_timeout_seconds == 360.0
    assert first_token_timeout_options(_agent(**{KEY: 0})).max_timeout_seconds == 10800.0
    # 上限低于 dynamic_timeout_max 才收紧；更大的值不放宽 dynamic_timeout_max。
    assert first_token_timeout_options(_agent(**{KEY: 20000})).max_timeout_seconds == 10800.0
    # 用户把下限配得比上限大时，上限抬到下限，区间不倒置。
    inverted = first_token_timeout_options(_agent(**{KEY: 60, "dynamic_timeout_min": 120}))
    assert inverted.min_timeout_seconds == inverted.max_timeout_seconds == 120.0
    # 配置缺失该键（旧测试替身）时等同 0：不单设上限。
    legacy = _agent()
    del legacy.config.model_first_event_timeout_max_seconds
    assert first_token_timeout_options(legacy).max_timeout_seconds == 10800.0


def test_production_316k_streaming_budget_is_capped_not_3168_seconds() -> None:
    agent = _agent()
    estimate = _estimate(agent, PROD_INPUT_TOKENS)
    # 新先验 2000 token/s：(316210/2000 + 3) * 2 = 322.21 秒，且不超过 360。
    assert estimate.source == "estimated_rate"
    assert estimate.timeout_seconds == pytest.approx(322.21)
    assert estimate.timeout_seconds <= 360.0

    # 旧先验 200 token/s 复现真机 3168 秒；同一请求在新上限下被夹到 360。
    legacy_rate = FirstTokenTimeoutOptions(
        estimated_prefill_tokens_per_second=200.0, safety_margin=2.0, min_timeout_seconds=30.0,
        max_timeout_seconds=10800.0)
    legacy = estimate_first_token_timeout(FirstTokenTimeoutParams(
        input_tokens=PROD_INPUT_TOKENS, ledger=ModelCallLedger(), options=legacy_rate))
    assert legacy.timeout_seconds == pytest.approx(3168.1)
    capped = estimate_first_token_timeout(FirstTokenTimeoutParams(
        input_tokens=PROD_INPUT_TOKENS, ledger=ModelCallLedger(),
        options=FirstTokenTimeoutOptions(
            estimated_prefill_tokens_per_second=200.0, safety_margin=2.0, min_timeout_seconds=30.0,
            max_timeout_seconds=first_token_timeout_options(agent).max_timeout_seconds)))
    assert capped.timeout_seconds == 360.0


def test_production_sequence_with_four_fast_calls_stays_within_cap() -> None:
    # 真机前 4 次同模型调用首包约 6 秒。供应商未报告缓存时，这些远快于先验的样本被判缓存疑似，
    # 不能证明冷预填充速度：第 5 次按"先验冷预填充 + 实测首包"再乘安全边际，仍在 360 以内而不是 3168 秒。
    ledger = _ledger_with([{"input_tokens": 300_000 + index * 4000, "ttft": 6.0} for index in range(4)])
    assert all(record.cache_suspected for record in ledger.records())
    estimate = _estimate(_agent(), PROD_INPUT_TOKENS, ledger=ledger)
    assert estimate.source == "observed_ttft_n4"
    assert estimate.timeout_seconds == pytest.approx((PROD_INPUT_TOKENS / 2000.0 + 6.0) * 2.0)
    assert estimate.timeout_seconds <= 360.0
    # 设 0 退回 dynamic_timeout_max 时也不会回到 3168 秒。
    assert _estimate(_agent(**{KEY: 0}), PROD_INPUT_TOKENS, ledger=ledger).timeout_seconds < 360.0

    # 供应商报告了缓存命中（28 万/30 万）：未命中速度可测且快于先验，只保留无边际的冷预填充下限。
    reported = _ledger_with([
        {"input_tokens": 300_000 + index * 4000, "cached": 280_000, "ttft": 6.0} for index in range(4)])
    fast = _estimate(_agent(), PROD_INPUT_TOKENS, ledger=reported)
    assert fast.timeout_seconds == pytest.approx(PROD_INPUT_TOKENS / 2000.0 + 6.0)
    assert fast.timeout_seconds < 200.0


def test_effective_request_timeout_keeps_dynamic_max_not_first_event_cap() -> None:
    agent = _agent()
    # 首包预算 360 + 8192/20 输出估算 = 769.6 秒 > 360：非流式总时限仍按 dynamic_timeout_max 夹取。
    assert effective_model_request_timeout_seconds(agent, 360.0) == pytest.approx(769.6)
    huge = effective_model_request_timeout_seconds(agent, 20_000.0)
    assert huge == pytest.approx(10800.0)


# ---------------------------------------------------------------- 3. 慢模型与关闭上限


def test_slow_self_hosted_model_extrapolates_from_observed_ttft() -> None:
    # 300 token/s 的自建模型：2 万 token 首包约 67 秒。
    ledger = _ledger_with([{"input_tokens": 20_000, "ttft": ttft} for ttft in (66.0, 67.0, 68.0)])
    agent = _agent()
    estimate = _estimate(agent, 40_000, ledger=ledger)
    assert estimate.source == "observed_ttft_n3"
    seconds_per_token = (67.0 - 3.0) / 20_000
    assert estimate.prefill_seconds == pytest.approx(40_000 * seconds_per_token)
    assert estimate.timeout_seconds == pytest.approx((40_000 * seconds_per_token + 3.0) * 2.0)
    # 不会被固定先验提前掐断：真实冷首包约 40000/300 ≈ 133 秒。
    fallback = _estimate(agent, 40_000)
    assert fallback.timeout_seconds < 40_000 / 300.0 < estimate.timeout_seconds

    # 更大的输入：默认上限 360 封顶，设 0 后按实测外推到 dynamic_timeout_max 以内。
    assert _estimate(agent, 120_000, ledger=ledger).timeout_seconds == 360.0
    unbounded = _estimate(_agent(**{KEY: 0}), 120_000, ledger=ledger)
    assert unbounded.timeout_seconds == pytest.approx((120_000 * seconds_per_token + 3.0) * 2.0)
    assert unbounded.timeout_seconds > 120_000 / 300.0
    assert _estimate(_agent(**{KEY: 0}), 10_000_000, ledger=ledger).timeout_seconds == 10800.0


def test_slow_model_with_reported_cache_uses_uncached_speed_for_cold_prefill() -> None:
    # 4 万 token 中 3.5 万命中缓存，首包 20 秒：未命中部分只有约 250 token/s。
    ledger = _ledger_with([{"input_tokens": 40_000, "cached": 35_000, "ttft": 20.0} for _ in range(3)])
    estimate = _estimate(_agent(**{KEY: 0}), 45_000, ledger=ledger)
    seconds_per_token = (20.0 - 3.0) / 5_000
    assert estimate.timeout_seconds == pytest.approx((45_000 * seconds_per_token + 3.0) * 2.0)
    # 全部缓存失效时真实首包约 45000/294 ≈ 153 秒，预算留足余量。
    assert estimate.timeout_seconds > 45_000 * seconds_per_token * 1.9


# ---------------------------------------------------------------- 3b. 首事件超时后逐次上调


# 函数用途: 按运行时顺序登记一次物理尝试：开始前估算并写入 first_token_timeout_estimate，随后以给定阶段超时。
def _timed_out_attempt(
    ledger: ModelCallLedger,
    clock: _Clock,
    agent: SimpleNamespace,
    *,
    index: int,
    input_tokens: int,
    stage: str = "first_event",
    with_estimate: bool = True,
    model: str = MODEL,
):
    estimate = _estimate(agent, input_tokens, ledger=ledger)
    call_id = f"{model}-timeout-{index}"
    ledger.started(ModelCallStartedParams(
        call_id=call_id, backend="test", model=model, input_tokens=input_tokens,
        metadata={"first_token_timeout_estimate": estimate.to_dict()} if with_estimate else {},
    ))
    waited = estimate.timeout_seconds
    clock.value += waited
    ledger.timeout(ModelCallTimeoutParams(
        call_id=call_id, timeout_seconds=1234.0, timeout_stage=stage, elapsed_seconds=waited))
    clock.value += 1.0
    return estimate


def test_slow_model_without_history_escalates_first_event_budget_across_retries() -> None:
    # 300 token/s 的自建模型、1.5 万 token 首包约 50 秒，账本里还没有任何成功样本。
    clock = _Clock()
    ledger = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    agent = _agent()
    budgets = [_timed_out_attempt(ledger, clock, agent, index=index, input_tokens=15_000).timeout_seconds
               for index in range(6)]
    # 先验只给 max(30, (7.5+3)*2)=30 秒；每次首事件超时后翻倍，直到 360 上限。
    assert budgets == [30.0, 60.0, 120.0, 240.0, 360.0, 360.0]
    assert budgets[2] > 15_000 / 300.0  # 默认重试阶梯内第 3 次尝试就够慢模型冷首包
    assert _estimate(agent, 15_000, ledger=ledger).source == "estimated_rate_after_first_event_timeout"

    # 同模型一旦拿到首包，上调立即解除，回到按实测/先验估算。
    _sample(ledger, clock, index=99, input_tokens=15_000, ttft=50.0)
    after_success = _estimate(agent, 15_000, ledger=ledger)
    assert not after_success.source.endswith("_after_first_event_timeout")
    assert after_success.timeout_seconds < 360.0


def test_first_event_escalation_scope_queue_and_fallbacks() -> None:
    clock = _Clock()
    ledger = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    agent = _agent()
    _timed_out_attempt(ledger, clock, agent, index=0, input_tokens=15_000, model="other-model")
    _timed_out_attempt(ledger, clock, agent, index=1, input_tokens=15_000, stage="stream_idle")
    # 别的模型的首事件超时、本模型的流空闲超时都不上调首包预算。
    assert _estimate(agent, 15_000, ledger=ledger).timeout_seconds == 30.0

    # 排队预算不跟着翻倍：只把上次的首包预算（不含排队）乘安全边际，再另加排队。
    queued_agent = _agent(model_queue_wait_seconds=1800.0)
    queued = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    first = _timed_out_attempt(queued, clock, queued_agent, index=2, input_tokens=15_000)
    assert first.timeout_seconds == 30.0 + 1800.0
    second = _estimate(queued_agent, 15_000, ledger=queued)
    assert second.timeout_seconds == 60.0 + 1800.0 and second.queue_wait_seconds == 1800.0

    # 没有估算元数据的记录（辅助调用）按实际等待秒数上调；设 0 时上调不受 360 限制、仍受 dynamic_timeout_max 限制。
    bare = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    unbounded = _agent(**{KEY: 0})
    clock.value += 1.0
    bare.started(ModelCallStartedParams(call_id="aux-timeout", backend="test", model=MODEL, input_tokens=15_000))
    clock.value += 500.0
    bare.timeout(ModelCallTimeoutParams(call_id="aux-timeout", timeout_seconds=500.0, timeout_stage="first_event",
                                        elapsed_seconds=500.0))
    assert _estimate(unbounded, 15_000, ledger=bare).timeout_seconds == 1000.0
    assert _estimate(agent, 15_000, ledger=bare).timeout_seconds == 360.0


def _first_event_timeout_then(ledger: ModelCallLedger, clock: _Clock, agent: SimpleNamespace) -> None:
    _timed_out_attempt(ledger, clock, agent, index=0, input_tokens=15_000)
    assert _estimate(agent, 15_000, ledger=ledger).timeout_seconds == 60.0  # 前提：已进入上调


def test_finished_call_without_visible_first_token_clears_escalation() -> None:
    # 纯工具调用 / 结构化 / 非流式完成不经可见文本首包回调：finished 但 first_token_latency 为 None，仍是同模型的成功结局。
    clock = _Clock()
    ledger = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    agent = _agent()
    _first_event_timeout_then(ledger, clock, agent)
    ledger.started(ModelCallStartedParams(call_id="tool-only", backend="test", model=MODEL, input_tokens=15_000))
    clock.value += 8.0
    # 在途（还没结局）的同模型调用不清除上调。
    assert _estimate(agent, 15_000, ledger=ledger).timeout_seconds == 60.0
    finished = ledger.finished(ModelCallFinishParams(call_id="tool-only", output_tokens=20))
    assert finished.status == "finished" and finished.first_token_latency_seconds is None
    cleared = _estimate(agent, 15_000, ledger=ledger)
    assert cleared.timeout_seconds == 30.0 and cleared.source == "estimated_rate"


@pytest.mark.parametrize("stage", ["stream_idle", "wall_clock"])
def test_non_first_event_timeout_clears_escalation(stage: str) -> None:
    clock = _Clock()
    ledger = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    agent = _agent()
    _first_event_timeout_then(ledger, clock, agent)
    _timed_out_attempt(ledger, clock, agent, index=1, input_tokens=15_000, stage=stage)
    assert _estimate(agent, 15_000, ledger=ledger).timeout_seconds == 30.0


def test_auxiliary_first_event_timeout_escalates_without_queued_wait() -> None:
    from agent_py_agent.agent.conversation import auxiliary_model_call as cab

    clock = _Clock()
    ledger = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    agent = _agent(ledger=ledger, model_queue_wait_seconds=1800.0)
    request = cab.AuxiliaryModelCallRequest(agent, "压缩这段历史", purpose="auxiliary")
    backend = SimpleNamespace(name="aux-test", stream_enabled=True)
    _, call_id, input_tokens = cab._start_auxiliary_call(request, backend)
    planned = ledger.record(call_id).metadata["first_token_timeout_estimate"]
    assert planned["queue_wait_seconds"] == 1800.0
    assert planned["timeout_seconds"] == pytest.approx(30.0 + 1800.0)
    assert cab._auxiliary_first_event_budget(request, input_tokens) == pytest.approx(planned["timeout_seconds"])

    # 真实等待含 1800 秒排队预算：按实际等待上调会直接顶到 360；应只按首包预算 30 秒翻倍。
    stall = ProviderTimeoutError("first event stalled", stage="first_event")
    cab._record_auxiliary_failure(ledger, cab._AuxiliaryFailureCall(
        call_id=call_id, exc=stall, started_at=time.monotonic() - 1830.0, label="aux-test"))
    assert ledger.record(call_id).status == "timed_out"
    escalated = _estimate(agent, input_tokens, ledger=ledger)
    assert escalated.timeout_seconds == pytest.approx(60.0 + 1800.0)
    assert escalated.queue_wait_seconds == 1800.0


def _non_stream_request(*, stream_enabled: bool, **overrides: object) -> SimpleNamespace:
    agent = _agent(**overrides)
    agent.backend = SimpleNamespace(name="plain", model_name=MODEL, max_tokens=8192, stream_enabled=stream_enabled)
    return SimpleNamespace(agent=agent, prompt="", params=None)


@pytest.mark.parametrize("cap", [360, 60])
def test_non_streaming_request_timeout_not_capped_by_first_event_cap(cap: int) -> None:
    from agent_py_agent.agent.agent_core.model.call_runtime import start_model_call_record

    snapshot = SimpleNamespace(current_tokens=500_000, usage_binding=None,
                               to_public_dict=lambda: {"current_tokens": 500_000})
    plain = _non_stream_request(stream_enabled=False, **{KEY: cap})
    _, _, plain_estimate = start_model_call_record(plain, context_snapshot=snapshot)
    # 非流式：首包估算只受 dynamic_timeout_max 夹取，(500000/2000 + 3) * 2 = 506 秒。
    assert plain_estimate.timeout_seconds == pytest.approx(506.0)
    plain_total = effective_model_request_timeout_seconds(plain.agent, plain_estimate.timeout_seconds)
    assert plain_total == pytest.approx(506.0 + 8192 / 20.0)

    streaming = _non_stream_request(stream_enabled=True, **{KEY: cap})
    _, _, stream_estimate = start_model_call_record(streaming, context_snapshot=snapshot)
    assert stream_estimate.timeout_seconds == pytest.approx(max(30.0, float(cap)))
    assert plain_total > effective_model_request_timeout_seconds(streaming.agent, stream_estimate.timeout_seconds)


# ---------------------------------------------------------------- 4. 快模型与缓存


def test_fast_cached_model_keeps_cold_prefill_floor_well_within_cap() -> None:
    # 30 万 token 中 28 万命中缓存，首包 6 秒：未命中速度远快于先验。
    ledger = _ledger_with([{"input_tokens": 300_000, "cached": 280_000, "ttft": 6.0} for _ in range(3)])
    estimate = _estimate(_agent(), PROD_INPUT_TOKENS, ledger=ledger)
    cold_floor = PROD_INPUT_TOKENS / 2000.0 + 6.0
    assert estimate.source == "observed_ttft_n3"
    assert estimate.timeout_seconds == pytest.approx(cold_floor)
    assert estimate.timeout_seconds >= PROD_INPUT_TOKENS / 2000.0  # 缓存突然失效也按先验冷预填充放行
    assert estimate.timeout_seconds < 200.0  # 远低于 360 的上限，不再等几分钟以上

    # 小上下文保持短预算（受 dynamic_timeout_min=30 托底）。
    assert _estimate(_agent(), 20_000, ledger=ledger).timeout_seconds == 30.0


def test_fully_cached_samples_without_measurable_prefill_do_not_lower_prior() -> None:
    # 未命中量太少（开销主导）测不出预填充速度：不能低于固定先验估计。
    ledger = _ledger_with([{"input_tokens": 300_000, "cached": 299_000, "ttft": 6.0} for _ in range(3)])
    agent = _agent()
    observed = _estimate(agent, PROD_INPUT_TOKENS, ledger=ledger)
    assert observed.source == "observed_ttft_n3"
    assert observed.timeout_seconds >= _estimate(agent, PROD_INPUT_TOKENS).timeout_seconds


def test_observed_path_needs_same_model_samples_and_keeps_probe_priority() -> None:
    ledger = _ledger_with([{"input_tokens": 300_000, "ttft": 6.0, "model": "other-model"} for _ in range(3)])
    ledger_one = _ledger_with([{"input_tokens": 300_000, "ttft": 6.0}])
    agent = _agent()
    assert _estimate(agent, PROD_INPUT_TOKENS, ledger=ledger).source == "estimated_rate"
    assert _estimate(agent, PROD_INPUT_TOKENS, ledger=ledger_one).source == "estimated_rate"
    # model 为空（旧调用方）时不按实测估计。
    same = _ledger_with([{"input_tokens": 300_000, "ttft": 6.0} for _ in range(3)])
    blank = estimate_first_token_timeout(FirstTokenTimeoutParams(
        input_tokens=PROD_INPUT_TOKENS, ledger=same, options=first_token_timeout_options(agent)))
    assert blank.source == "estimated_rate"
    # 在途（只到首包）的同模型调用同样是有效样本。
    inflight = _ledger_with([{"input_tokens": 300_000, "ttft": 6.0, "finish": False} for _ in range(2)])
    assert _estimate(agent, PROD_INPUT_TOKENS, ledger=inflight).source == "observed_ttft_n2"

    # 5k/10k 探针仍是第一优先级。
    clock = _Clock()
    probes = ModelCallLedger(context=ModelCallLedgerContext(now=clock.now))
    for index, (tokens, latency) in enumerate([(5000, 13.0), (5000, 13.5), (10000, 23.0), (10000, 23.5)]):
        call_id = f"probe-{index}"
        probes.started(ModelCallStartedParams(call_id=call_id, backend="test", model=MODEL,
                                              input_tokens=tokens, is_probe=True))
        clock.value += latency
        probes.first_token(ModelCallFirstTokenParams(call_id=call_id))
    for index in range(3):
        _sample(probes, clock, index=100 + index, input_tokens=300_000, ttft=6.0)
    assert _estimate(agent, 15_000, ledger=probes).source == "probe_5k_10k_n2"


# ---------------------------------------------------------------- 5. 排队预算与辅助调用


def test_queue_wait_still_adds_on_top_of_capped_estimate() -> None:
    queued = _estimate(_agent(model_queue_wait_seconds=1800.0), 2_000_000)
    assert queued.queue_wait_seconds == 1800.0
    assert queued.timeout_seconds == pytest.approx(360.0 + 1800.0)


def test_auxiliary_model_call_inherits_cap_and_observed_model() -> None:
    from agent_py_agent.agent.conversation import auxiliary_model_call as cab

    capped = cab._auxiliary_first_event_budget(SimpleNamespace(agent=_agent(ledger=ModelCallLedger())), 2_000_000)
    assert capped == 360.0
    opt_out = cab._auxiliary_first_event_budget(
        SimpleNamespace(agent=_agent(ledger=ModelCallLedger(), **{KEY: 0})), 2_000_000)
    assert opt_out == pytest.approx((2_000_000 / 2000.0 + 3.0) * 2.0)

    # 辅助调用把本模型名交给估算：同模型慢样本让预算按实测上调。
    slow = _ledger_with([{"input_tokens": 20_000, "ttft": 67.0} for _ in range(3)])
    agent = _agent(ledger=slow, **{KEY: 0})
    budget = cab._auxiliary_first_event_budget(SimpleNamespace(agent=agent), 40_000)
    assert budget == pytest.approx(_estimate(agent, 40_000, ledger=slow).timeout_seconds)
    assert budget > _estimate(agent, 40_000).timeout_seconds


# ---------------------------------------------------------------- 6. 结构化日志与自动恢复


def _secret_free(text: str) -> None:
    for secret in ("sk-live-SECRET", "QUERY-SECRET", "/v1/chat", "user:", "PROMPT-SECRET"):
        assert secret not in text


def _warning_lines(caplog: pytest.LogCaptureFixture, prefix: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.getMessage().startswith(prefix)
    ]


def _secret_request(**overrides: object) -> GatewayRequest:
    values: dict[str, object] = {
        "api_base": "https://user:sk-live-SECRET@api.example.test",
        "api_key": "sk-live-SECRET",
        "path": "/v1/chat/completions?api_key=QUERY-SECRET",
        "payload": {"messages": [{"role": "user", "content": "PROMPT-SECRET"}]},
        "headers": {"Authorization": "Bearer sk-live-SECRET"},
        "timeout": 240,
        "first_event_timeout": 164.5,
    }
    values.update(overrides)
    return GatewayRequest(**values)  # type: ignore[arg-type]


def test_stream_timeout_error_logs_structured_warning_without_secrets(caplog) -> None:
    caplog.set_level(logging.WARNING, logger=_GATEWAY_LOGGER)
    request = _secret_request()
    first = gateway_helpers._stream_timeout_error(request, "first_event", wait_phase="handshake")
    idle = gateway_helpers._stream_timeout_error(request, "stream_idle")
    wall = gateway_helpers._stream_timeout_error(request, "wall_clock")
    assert (first.stage, idle.stage, wall.stage) == ("first_event", "stream_idle", "wall_clock")

    lines = _warning_lines(caplog, "MODEL_STREAM_TIMEOUT")
    assert lines == [
        "MODEL_STREAM_TIMEOUT stage=first_event timeout_s=164.5 provider=- model=- wait_phase=handshake",
        "MODEL_STREAM_TIMEOUT stage=stream_idle timeout_s=240 provider=- model=- wait_phase=-",
        "MODEL_STREAM_TIMEOUT stage=wall_clock timeout_s=- provider=- model=- wait_phase=-",
    ]
    _secret_free(caplog.text)


def test_iter_sse_first_event_and_idle_timeouts_log_structured_warning(caplog, monkeypatch) -> None:
    caplog.set_level(logging.WARNING, logger=_GATEWAY_LOGGER)
    # 首事件阶段：只有 SSE 注释保活、首包期限已过 -> first_event，记录调用方传入的真实首包预算。
    with pytest.raises(ProviderTimeoutError) as first:
        list(gateway_helpers._iter_sse_data_lines(
            iter([b": keepalive"]), timeout=30, url=_SECRET_URL, on_data_line=lambda: None,
            initial_deadline=time.monotonic() - 1.0, first_event_timeout=164.0,
        ))
    assert first.value.stage == "first_event"

    # 流空闲阶段：首条 data 之后滚动空闲期限已过 -> stream_idle，记录空闲窗口。
    monkeypatch.setattr(gateway_helpers, "_stream_deadline", lambda _timeout: time.monotonic() - 1.0)
    lines: list[str] = []
    with pytest.raises(ProviderTimeoutError) as idle:
        for line in gateway_helpers._iter_sse_data_lines(
            iter([b"data: {\"n\":1}", b": keepalive"]), timeout=30, url=_SECRET_URL,
            on_data_line=lambda: None, first_event_timeout=164.0,
        ):
            lines.append(line)
    assert lines == ["{\"n\":1}"] and idle.value.stage == "stream_idle"

    assert _warning_lines(caplog, "MODEL_STREAM_TIMEOUT") == [
        "MODEL_STREAM_TIMEOUT stage=first_event timeout_s=164 provider=- model=- wait_phase=-",
        "MODEL_STREAM_TIMEOUT stage=stream_idle timeout_s=30 provider=- model=- wait_phase=-",
    ]
    _secret_free(caplog.text)


def test_auto_resume_logs_retry_and_attempt_budget_exhaustion(caplog, monkeypatch) -> None:
    caplog.set_level(logging.WARNING, logger=_RESUME_LOGGER)
    monkeypatch.setattr(provider_transient_auto_resume, "wait_interruptibly", lambda _delay: None)
    monkeypatch.setattr(provider_transient_auto_resume, "apply_retry_jitter", lambda value, **_kw: value)
    monkeypatch.setattr(provider_transient_auto_resume, "provider_transient_retry_delays",
                        lambda _policy=None: (2.0, 5.0))

    def always_stalls() -> str:
        raise ProviderTimeoutError(
            f"模型接口等待首个流式事件超时: first_event_timeout=360s url={_SECRET_URL} prompt=PROMPT-SECRET",
            stage="first_event",
        )

    with pytest.raises(ProviderTimeoutError):
        provider_transient_auto_resume.run_with_provider_transient_auto_resume(always_stalls)

    assert _warning_lines(caplog, "PROVIDER_TRANSIENT_AUTO_RESUME") == [
        "PROVIDER_TRANSIENT_AUTO_RESUME attempt=1 total=2 wait_s=2.0 error_type=ProviderTimeoutError "
        "stage=first_event budget_exhausted=false reason=retry provider=- model=- http_status=- error_code=-",
        "PROVIDER_TRANSIENT_AUTO_RESUME attempt=2 total=2 wait_s=5.0 error_type=ProviderTimeoutError "
        "stage=first_event budget_exhausted=false reason=retry provider=- model=- http_status=- error_code=-",
        "PROVIDER_TRANSIENT_AUTO_RESUME attempt=3 total=2 wait_s=0.0 error_type=ProviderTimeoutError "
        "stage=first_event budget_exhausted=true reason=attempts_exhausted provider=- model=- http_status=- error_code=-",
    ]
    _secret_free(caplog.text)


def test_auto_resume_logs_time_budget_exhaustion(caplog, monkeypatch) -> None:
    caplog.set_level(logging.WARNING, logger=_RESUME_LOGGER)
    monkeypatch.setattr(provider_transient_auto_resume, "wait_interruptibly", lambda _delay: None)
    monkeypatch.setattr(provider_transient_auto_resume, "apply_retry_jitter", lambda value, **_kw: value)
    monkeypatch.setattr(provider_transient_auto_resume, "provider_transient_retry_delays",
                        lambda _policy=None: (600.0,))
    monkeypatch.setattr(provider_transient_auto_resume, "provider_transient_total_budget_seconds",
                        lambda _policy=None: 60.0)

    def idle() -> str:
        raise ProviderTimeoutError(f"idle url={_SECRET_URL}", stage="stream_idle")

    with pytest.raises(ProviderTimeoutError):
        provider_transient_auto_resume.run_with_provider_transient_auto_resume(idle)
    assert _warning_lines(caplog, "PROVIDER_TRANSIENT_AUTO_RESUME") == [
        "PROVIDER_TRANSIENT_AUTO_RESUME attempt=1 total=1 wait_s=600.0 error_type=ProviderTimeoutError "
        "stage=stream_idle budget_exhausted=true reason=time_budget provider=- model=- http_status=- error_code=-",
    ]
    _secret_free(caplog.text)


class _StallOnceHandler(BaseHTTPRequestHandler):
    hits = 0
    lock = threading.Lock()

    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        with _StallOnceHandler.lock:
            _StallOnceHandler.hits += 1
            hit = _StallOnceHandler.hits
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if hit == 1:
            # 真机形态：连接已建立、只有保活注释没有 data，首事件一直不来。
            for _ in range(15):
                try:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.2)
            return
        self.wfile.write(b"data: {\"ok\":true}\n\n")
        self.wfile.flush()

    def log_message(self, *args: object) -> None:
        del args


def test_real_loopback_first_event_stall_times_out_then_recovers_via_auto_resume(caplog, monkeypatch) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(provider_transient_auto_resume, "wait_interruptibly", lambda _delay: None)
    monkeypatch.setattr(provider_transient_auto_resume, "apply_retry_jitter", lambda value, **_kw: value)
    monkeypatch.setattr(provider_transient_auto_resume, "provider_transient_retry_delays",
                        lambda _policy=None: (0.01,))
    _StallOnceHandler.hits = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StallOnceHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = GatewayRequest(
            api_base=f"http://127.0.0.1:{int(server.server_address[1])}",
            api_key="sk-live-SECRET",
            path="/v1/chat/completions",
            payload={"model": MODEL, "messages": [{"role": "user", "content": "PROMPT-SECRET"}]},
            headers={},
            timeout=30,
            first_event_timeout=0.6,
        )
        started = time.monotonic()
        result = provider_transient_auto_resume.run_with_provider_transient_auto_resume(
            lambda: list(post_stream_iter(request)))
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result == ["{\"ok\":true}"]
    assert _StallOnceHandler.hits == 2
    assert elapsed < 2.5, f"首事件卡住应在首包预算处掐断后立即重试，实际 {elapsed:.2f}s"
    stream_lines = _warning_lines(caplog, "MODEL_STREAM_TIMEOUT")
    assert stream_lines and all(line.startswith("MODEL_STREAM_TIMEOUT stage=first_event timeout_s=1 ")
                                for line in stream_lines)
    assert _warning_lines(caplog, "PROVIDER_TRANSIENT_AUTO_RESUME") == [
        "PROVIDER_TRANSIENT_AUTO_RESUME attempt=1 total=1 wait_s=0.0 error_type=ProviderTimeoutError "
        "stage=first_event budget_exhausted=false reason=retry provider=- model=fast-stream-model http_status=- error_code=-",
    ]
    _secret_free(caplog.text)
