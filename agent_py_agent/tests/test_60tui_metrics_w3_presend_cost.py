"""60-TUI 2026-11-27 审计 10a/10c 回归：发送前本地拒绝不冒充上游错误；自部署未定价模型不记保守默认 USD。

10a：tool_model_generation 原先把 try 内除 ModelCallAbandonedError 外的一切异常记成 outcome="error" 且耗时≈0，
共享退避未放行（ProviderRetryBlocked）、预算拒绝（RequestBudgetExceeded）等根本没发出 HTTP 的本地拒绝因此冒充
OpenAICompatibleBackend 的 ≤50 ms 错误。现在单列 outcome="not_sent" 且不观察耗时；本次调用已有物理尝试时仍记 error。
10c：Colab vLLM（trycloudflare 隧道）上的 qwen3.6-35b-a3b 没配单价，按保守默认 15/75 USD/Mtok 累计出虚假成本。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation
from agent_py_agent.agent.agent_core.model import llm_metrics
from agent_py_agent.agent.backends import gateway_helpers
from agent_py_agent.agent.backends.provider_backoff import (
    ProviderRetryBlocked,
    ProviderRetryBudgetExpired,
)
from agent_py_agent.agent.backends.provider_send_gate import ProviderSendRefused
from agent_py_agent.agent.backends.request_budget import RequestBudgetExceeded
from agent_py_agent.agent.llm_scale import model_pricing
from agent_py_agent.agent.observability.metrics import (
    default_registry,
    reset_default_registry_for_test,
)

_QWEN = "qwen3.6-35b-a3b"
_TUNNEL = "https://abc-def.trycloudflare.com/v1"


@pytest.fixture(autouse=True)
def _fresh_registry():
    reset_default_registry_for_test()
    llm_metrics.reset_for_test()
    yield
    reset_default_registry_for_test()
    llm_metrics.reset_for_test()


class _Backend:
    def __init__(self, *, error: BaseException | None = None, attempt_first: bool = False,
                 response: object = None, api_base: str = "", model_name: str = _QWEN) -> None:
        self._error, self._attempt_first, self._response = error, attempt_first, response
        self.api_base, self.model_name = api_base, model_name

    def generate(self, prompt: str, **kwargs: object) -> object:
        if self._attempt_first:
            # 与真实 HTTP 路径一致：物理尝试在网络 I/O 前先发 started 事件。
            gateway_helpers._emit_provider_attempt({"attempt_id": "http-1", "status": "started"})
        if self._error is not None:
            raise self._error
        return self._response


def _state() -> SimpleNamespace:
    return SimpleNamespace(
        liveness=tool_model_generation._CallLiveness(), agent=SimpleNamespace(conversation_store=None),
        params=SimpleNamespace(), ledger=None, call_id="w3-call", retry_sink=None, tools=None,
        messages=None, on_chunk=None, tool_choice=None,
    )


def _budget_error() -> RequestBudgetExceeded:
    return RequestBudgetExceeded(reason="input_overflow", input_tokens=9, output_ceiling=1, context_window_tokens=8)


@pytest.mark.parametrize("error", [ProviderRetryBlocked(3.0), ProviderRetryBudgetExpired(), _budget_error(),
                                   ProviderSendRefused("permit_missing")])
def test_pre_send_rejection_types(error: BaseException) -> None:
    assert llm_metrics.is_pre_send_rejection(error)


@pytest.mark.parametrize("error", [None, RuntimeError("boom"), InterruptedError("stop"), TimeoutError("late")])
def test_other_failures_are_not_pre_send(error: BaseException | None) -> None:
    assert not llm_metrics.is_pre_send_rejection(error)


def test_record_not_sent_has_own_outcome_and_no_latency() -> None:
    llm_metrics.record_llm_call("OpenAICompatibleBackend", 0.001, None, ok=False, not_sent=True)
    text = default_registry().render()
    assert 'agent_llm_calls_total{backend="OpenAICompatibleBackend",outcome="not_sent"} 1' in text
    assert 'outcome="error"' not in text
    assert "agent_llm_duration_seconds_count" not in text  # ≈0 的本地拒绝不进延迟直方图


def test_not_sent_flag_is_ignored_for_success() -> None:
    llm_metrics.record_llm_call("B", 0.2, None, ok=True, not_sent=True)
    assert 'agent_llm_calls_total{backend="B",outcome="ok"} 1' in default_registry().render()


@pytest.mark.parametrize("error", [ProviderRetryBlocked(2.0), _budget_error()])
def test_seam_counts_pre_send_rejection_as_not_sent(error: BaseException) -> None:
    with pytest.raises(type(error)):
        tool_model_generation._invoke_backend_generate(_Backend(error=error), "hi", _state())
    text = default_registry().render()
    assert 'agent_llm_calls_total{backend="_Backend",outcome="not_sent"} 1' in text
    assert 'outcome="error"' not in text


def test_seam_keeps_error_when_a_physical_attempt_already_started() -> None:
    # 同一次调用里先有物理尝试（上游已失败），之后的重试才被共享退避拦下：上游失败事实不能被说成"没发出去"。
    with pytest.raises(ProviderRetryBlocked):
        tool_model_generation._invoke_backend_generate(
            _Backend(error=ProviderRetryBlocked(1.0), attempt_first=True), "hi", _state())
    text = default_registry().render()
    assert 'agent_llm_calls_total{backend="_Backend",outcome="error"} 1' in text
    assert 'outcome="not_sent"' not in text


def test_seam_keeps_error_for_real_failures() -> None:
    with pytest.raises(RuntimeError):
        tool_model_generation._invoke_backend_generate(_Backend(error=RuntimeError("boom")), "hi", _state())
    assert 'agent_llm_calls_total{backend="_Backend",outcome="error"} 1' in default_registry().render()


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/v1", "http://localhost:8000/v1", "http://[::1]:8000/v1", "http://10.1.2.3/v1",
    "http://192.168.1.7:8000/v1", "http://100.64.0.9/v1", "http://[fd00::5]/v1", "http://vllm:8000/v1",
    "http://gpu.local/v1", "https://api.corp.internal/v1", _TUNNEL, "https://x.ngrok-free.app/v1",
])
def test_self_hosted_endpoints(url: str) -> None:
    assert model_pricing.is_self_hosted_endpoint(url)


@pytest.mark.parametrize("url", [
    "", "not a url", "https://api.openai.com/v1", "https://api.deepseek.com", "http://8.8.8.8/v1",
    "https://trycloudflare.com.evil.example/v1", "https://dashscope.aliyuncs.com/compatible-mode/v1",
])
def test_public_endpoints_are_not_self_hosted(url: str) -> None:
    assert not model_pricing.is_self_hosted_endpoint(url)


def test_self_hosted_unpriced_requires_both_facts() -> None:
    assert model_pricing.self_hosted_unpriced(_QWEN, _TUNNEL)
    assert not model_pricing.self_hosted_unpriced(_QWEN, "https://api.example.com/v1")  # 商用/未知端点：保守默认
    assert not model_pricing.self_hosted_unpriced(_QWEN, "")  # 不知道端点：保守默认
    assert not model_pricing.self_hosted_unpriced("deepseek-chat", "http://127.0.0.1:8000/v1")  # 配了单价按单价


def _usage() -> SimpleNamespace:
    return SimpleNamespace(usage={"input_tokens": 1_000_000, "output_tokens": 0})


def test_record_llm_cost_skips_self_hosted_unpriced_model() -> None:
    llm_metrics.record_llm_cost(_QWEN, _usage(), api_base=_TUNNEL)
    assert "agent_llm_cost_usd_total{" not in default_registry().render()


def test_record_llm_cost_keeps_conservative_fallback_for_public_endpoint() -> None:
    llm_metrics.record_llm_cost(_QWEN, _usage(), api_base="https://api.example.com/v1")
    llm_metrics.record_llm_cost(_QWEN + "-b", _usage())  # 旧调用形态（无端点）不变
    text = default_registry().render()
    assert f'agent_llm_cost_usd_total{{model="{_QWEN}"}} 15' in text
    assert f'agent_llm_cost_usd_total{{model="{_QWEN}-b"}} 15' in text


def test_record_run_cost_skips_self_hosted_and_reports_reason() -> None:
    rows: list[tuple] = []
    ledger = SimpleNamespace(record=lambda cost, **kw: rows.append((cost, kw)))
    usage = SimpleNamespace(usage={"input_tokens": 1000, "output_tokens": 10, "cache_read_input_tokens": 500})
    llm_metrics.record_run_cost("owner", "run", _QWEN, usage, ledger=ledger, api_base=_TUNNEL)
    assert rows == []
    text = default_registry().render()
    assert 'agent_llm_cost_accounting_issues_total{reason="self_hosted_unpriced"} 1' in text
    assert "partial_pricing" not in text
    llm_metrics.record_run_cost("owner", "run", _QWEN, usage, ledger=ledger, api_base="https://api.example.com/v1")
    assert len(rows) == 1 and rows[0][0] > 0  # 公网端点仍按保守默认记账


def test_seam_does_not_cost_self_hosted_unpriced_model() -> None:
    backend = _Backend(response=_usage(), api_base="http://127.0.0.1:8000/v1")
    tool_model_generation._invoke_backend_generate(backend, "hi", _state())
    text = default_registry().render()
    assert 'agent_llm_calls_total{backend="_Backend",outcome="ok"} 1' in text
    assert "agent_llm_cost_usd_total{" not in text
