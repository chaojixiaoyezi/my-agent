"""LLM: 压缩触发线不得高于物理输入上限（2026-11-27 60 路压测 P1：w28 COMPACT_ATTEMPT_BUDGET_EXHAUSTED）。

真机证据：Chat 后端（vLLM qwen3.6）窗口 200k、每次请求 max_tokens 50k，物理输入上限 150k，触发线却是 80% = 160k；
一次大工具结果把上下文推到 158,182，压缩请求本身已装不进一次发送，只能走分段路径并耗尽压缩预算。

规则：
- 非共享窗口（Chat/Messages）后端在输出预留可证时，触发线 = min(原触发线, 物理上限 − 工程余量 − 压缩尾缀预留)，
  与 Responses 共享窗口分支同一口径；收紧时 trigger_limit_reason = capacity。
- 上限仍有余量、或输出预留不可证（未显式配置窗口）时触发线不变。
- 发送前预检在收紧后的触发线处就发起压缩，而不是等到物理上限。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model.context_pressure import (
    model_request_input_ceiling,
    preflight_context_pressure_response,
)
from agent_py_agent.agent.agent_core.runtime.context_compactor import runtime_compact_policy
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.http import HttpBackend
from agent_py_agent.agent.backends.request_budget import (
    COMPACT_SUFFIX_ALLOWANCE_TOKENS,
    REQUEST_INPUT_SAFETY_TOKENS,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests._tool_runtime_harness import make_test_protocol_snapshot

MARGIN = REQUEST_INPUT_SAFETY_TOKENS + COMPACT_SUFFIX_ALLOWANCE_TOKENS


# 函数用途: 构造带 HTTP 后端的最小代理；configured_window=None 表示与后端窗口一致的显式配置。
def _agent(window=200_000, max_tokens=50_000, *, backend_name=None, configured_window=None, **config):
    backend = HttpBackend(BackendOptions(api_base="https://example.invalid", api_key="test-key",
                                         model_name="test-model", context_window_tokens=window, max_tokens=max_tokens))
    if backend_name:
        backend.name = backend_name
    return SimpleNamespace(backend=backend, config=AgentConfig(
        auto_save_memory=True, model_context_window_tokens=window if configured_window is None else configured_window,
        **config))


def test_chat_trigger_is_clamped_below_the_physical_input_ceiling():
    agent = _agent()
    policy = runtime_compact_policy(agent)
    ceiling = model_request_input_ceiling(agent, 200_000)
    assert ceiling == 150_000
    assert policy.trigger_tokens == ceiling - MARGIN == 143_856
    assert policy.trigger_limit_reason == "capacity" and policy.trigger_capped
    assert 0 < policy.recovery_target_tokens < policy.trigger_tokens


def test_chat_trigger_unchanged_when_the_ceiling_has_room():
    policy = runtime_compact_policy(_agent(max_tokens=8_000))
    assert policy.trigger_tokens == 160_000 and policy.trigger_limit_reason == "percent"


def test_chat_trigger_unchanged_without_a_provable_output_reserve():
    # 未显式配置窗口时输出预留不可证（model_request_input_ceiling 不扣输出），保持原触发线，不制造新错误。
    policy = runtime_compact_policy(_agent(configured_window=0))
    assert policy.trigger_tokens == 160_000 and policy.trigger_limit_reason == "percent"


def test_lower_absolute_cap_still_wins():
    policy = runtime_compact_policy(_agent(memory_compact_auto_trigger_max_tokens=100_000))
    assert policy.trigger_tokens == 100_000 and policy.trigger_limit_reason == "absolute_cap"


def test_chat_and_responses_share_one_capacity_formula():
    chat = runtime_compact_policy(_agent())
    responses = runtime_compact_policy(_agent(backend_name="openai_responses"))
    assert chat.trigger_tokens == responses.trigger_tokens == 143_856


def test_preflight_starts_compaction_at_the_clamped_trigger(monkeypatch):
    estimate = {"tokens": 0}
    monkeypatch.setattr("agent_py_agent.agent.agent_core.model.context_pressure.estimate_tokens",
                        lambda _value: estimate["tokens"])
    request = SimpleNamespace(agent=_agent(), prompt="测试", tool_rounds=0, params=SimpleNamespace(
        context_scope="default", live_archive_state={},
        tool_protocol_snapshot=make_test_protocol_snapshot(source_protocol="text")))
    estimate["tokens"] = 143_855
    assert preflight_context_pressure_response(request) is None
    estimate["tokens"] = 143_856
    response = preflight_context_pressure_response(request)
    assert response is not None
    # 收紧后的触发线先于物理上限：此时请求本身仍装得下，提示里不出现越过物理上限的说明。
    assert "request_input_ceiling=" not in response.text


@pytest.mark.parametrize("window", [250_000, 1_000_000])
def test_large_windows_trigger_with_room_for_the_compaction_request(window):
    # 触发线（窗口 4/5）恰好等于物理上限时同样收紧：到线那次压缩请求要装得下尾缀与工程余量。
    agent = _agent(window, window // 5, memory_compact_auto_trigger_max_tokens=0)
    policy = runtime_compact_policy(agent)
    assert policy.trigger_tokens == model_request_input_ceiling(agent, window) - MARGIN


@pytest.mark.parametrize(("window", "max_tokens", "percent", "expected"), [
    # 小窗口：固定 6k 余量会把触发线压到两成以下，改按续发同口径的 92% 物理上限兜底。
    (10_000, 2_000, 90, 7_360),
    (10_000, 4_000, 90, 5_520),
    # 触发线已在兜底线之下：不改。
    (10_000, 2_000, 50, 5_000),
    # 输出预留吃满窗口：物理上限非正，不收紧（由发送前预检报配置错误）。
    (10_000, 10_000, 90, 9_000),
])
def test_small_windows_use_the_continuation_fit_bound(window, max_tokens, percent, expected):
    policy = runtime_compact_policy(_agent(window, max_tokens, memory_compact_trigger_percent=percent))
    assert policy.trigger_tokens == expected
