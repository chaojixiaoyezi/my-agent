"""子代理模型供应失败的结构化三要素投影与 stage trace 中文类别（2026-12-05 实测）。

生产事实：17 个 HTTP 429 失败的子代理全部 error_code=""、error_details={}，主文案是
"runner 执行失败: HTTP 429: {"type":"error",...}" 原始 JSON；TUI 活动行显示英文类名
"模型请求失败：ProviderUsageLimitError"。

锁定：
- typed 供应异常都有已登记的结构化错误码；异常自带的 error_code（额度/窗口/配置/到总时长上限）原样保留。
- error_details 含结构化原因（类型、HTTP 状态、超时阶段、重试次数与耗时）、effect_outcome 与下一步，不复制供应商正文。
- 主文案是中文三要素（码+原因、副作用状态、下一步），不含原始 JSON；程序错误保留原 runner 文案。
- stage trace 活动行只显示中文类别（未知类型中文兜底），结构化 error_type 原样留在事件 JSON 与活动条目里。
全部为纯函数调用，零网络、零子进程。
"""

from __future__ import annotations

import pytest

from agent_py_agent.agent.agent_core.runner.stage_trace import (
    RunnerStageTraceBundle,
    _runner_activity_public_fields,
    _runner_activity_summary,
    provider_error_label,
)
from agent_py_agent.agent.agent_core.subagent_mixin import (
    _subagent_run_failure_evidence,
    _subagent_run_failure_message,
    _subagent_run_failure_type,
)
from agent_py_agent.agent.backends.errors import (
    ProviderConfigurationError,
    ProviderConnectionError,
    ProviderContextWindowError,
    ProviderQuotaExhaustedError,
    ProviderRequestRejectedError,
    ProviderTimeoutError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from agent_py_agent.agent.backends.provider_backoff import (
    PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED,
)
from agent_py_agent.agent.contracts.errors import ERROR_CONTRACTS

_RAW_429 = 'HTTP 429: {"type":"error","error":{"type":"rate_limit_error","message":"2062 token plan"}}'


# 函数用途: 按生产顺序跑一遍分类、证据与主文案。
def _project(exc: BaseException) -> tuple[str, str, dict, str]:
    failure_type = _subagent_run_failure_type(exc)
    code, details = _subagent_run_failure_evidence(exc, failure_type)
    return failure_type, code, details, _subagent_run_failure_message(exc, code, details)


@pytest.mark.parametrize(
    ("exc", "failure_type", "code", "label"),
    [
        (ProviderUsageLimitError(_RAW_429, status_code=429), "transient_error",
         "PROVIDER_REJECTION_RATE_LIMITED", "供应商限流"),
        (ProviderTransientError("upstream 503 body", status_code=503), "transient_error",
         "TRANSIENT_ERROR", "模型接口临时故障"),
        (ProviderTimeoutError("read timeout body", stage="first_event"), "provider_timeout",
         "PROVIDER_TIMEOUT", "模型接口请求超时"),
        (ProviderQuotaExhaustedError("quota body"), "provider_quota_exhausted",
         "PROVIDER_QUOTA_EXHAUSTED", "供应商额度已耗尽"),
        (ProviderContextWindowError("window body"), "runner_error",
         "MODEL_CONTEXT_WINDOW_EXCEEDED", "上下文超出模型窗口"),
        (ProviderConfigurationError("config body"), "runner_error",
         "PROVIDER_CONFIGURATION_INVALID", "模型供应商配置无效"),
        (ProviderConnectionError("dns body"), "runner_error",
         "PROVIDER_CONNECTION_FAILED", "无法连接模型供应商"),
        (ProviderRequestRejectedError("400 body", status_code=400), "runner_error",
         "PROVIDER_REQUEST_REJECTED", "供应商拒绝了请求"),
    ],
)
def test_typed_provider_failures_project_registered_codes_and_three_elements(exc, failure_type, code, label):
    actual_type, actual_code, details, message = _project(exc)

    assert actual_type == failure_type
    assert actual_code == code and actual_code in ERROR_CONTRACTS
    assert details["phase"] == "provider_request"
    assert details["cause"]["error_type"] == type(exc).__name__
    assert details["cause"]["label"] == label
    assert details["effect_scope"] == "provider_request_tools" and details["effect_outcome"] == "not_started"
    assert details["next_action"]
    # 主文案：码+中文原因；副作用状态；下一步。供应商原始正文与 JSON 一律不进。
    assert message.startswith(f"{code}：{label}")
    assert "本次模型调用未执行任何工具" in message and message.endswith(details["next_action"])
    assert str(exc) not in message and "{" not in message and "body" not in message
    assert "body" not in repr(details)


def test_rate_limit_keeps_http_status_and_supply_redispatch_next_action():
    _type, _code, details, message = _project(ProviderUsageLimitError(_RAW_429, status_code=429))

    assert details["cause"]["http_status"] == 429
    assert message.startswith("PROVIDER_REJECTION_RATE_LIMITED：供应商限流（HTTP 429）；")
    assert "provider_transient_redispatch_limit" in details["next_action"]


def test_retry_ladder_facts_and_budget_code_survive_into_the_projection():
    exc = ProviderUsageLimitError(_RAW_429, status_code=429)
    # 与 provider_transient_auto_resume 收口一致：就地补结构化事实，不换异常类型。
    exc.error_code = PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED
    exc.retry_budget_seconds = 1800.0
    exc.attempts = 6
    exc.elapsed_seconds = 1795.5
    exc.provider_retry_eligible = False

    failure_type, code, details, message = _project(exc)

    assert failure_type == "transient_error" and code == PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED
    assert details["cause"]["provider_attempts"] == 6
    assert details["cause"]["elapsed_seconds"] == 1795.5
    assert details["cause"]["retry_budget_seconds"] == 1800.0
    assert details["cause"]["provider_retry_eligible"] is False
    assert "自动重试共 6 次、耗时 1795.5s 后停止" in message


def test_timeout_stage_is_structured_and_quota_never_suggests_in_place_retry():
    _type, _code, timeout, timeout_message = _project(ProviderTimeoutError("x", stage="stream_idle"))
    _type, _code, quota, _quota_message = _project(ProviderQuotaExhaustedError("x"))

    assert timeout["cause"]["timeout_stage"] == "stream_idle"
    assert "阶段 stream_idle" in timeout_message
    assert "不要用同一凭据原地重试" in quota["next_action"]


def test_program_errors_keep_the_runner_error_shape():
    failure_type, code, details, message = _project(RuntimeError("bug in tool loop"))

    assert failure_type == "runner_error" and code == "" and details == {}
    assert message == "runner 执行失败: bug in tool loop"


@pytest.mark.parametrize(
    ("error_type", "label"),
    [
        ("ProviderUsageLimitError", "供应商限流"),
        ("ProviderTransientError", "模型接口临时故障"),
        ("ProviderTimeoutError", "模型接口请求超时"),
        ("ProviderQuotaExhaustedError", "供应商额度已耗尽"),
        ("ProviderContextWindowError", "上下文超出模型窗口"),
        ("ProviderResponseError", "模型响应异常"),
        ("ProviderConfigurationError", "模型供应商配置无效"),
        ("ProviderRequestRejectedError", "供应商拒绝了请求"),
        ("ProviderRetryBudgetExpired", "自动重试已到总时长上限"),
        ("SomeFutureVendorError", "模型接口异常"),
        ("", "模型接口异常"),
    ],
)
def test_stage_trace_failure_summary_is_chinese_and_keeps_structured_type(error_type, label):
    bundle = RunnerStageTraceBundle(agent=None, event_type="runner_model_request_failed", params=None,
                                    tool_rounds=3, payload={"error_type": error_type, "error_preview": _RAW_429})

    summary, tool = _runner_activity_summary(bundle)

    assert summary == f"模型请求失败：{label}" and tool == ""
    assert error_type not in summary or not error_type
    assert _runner_activity_public_fields(bundle) == {"error_type": error_type}


def test_provider_error_label_walks_the_exception_hierarchy():
    class VendorThrottle(ProviderUsageLimitError):
        pass

    assert provider_error_label(VendorThrottle("x")) == "供应商限流"
    assert provider_error_label(RuntimeError("x")) == "模型接口异常"
    assert provider_error_label("VendorThrottle") == "模型接口异常"
