"""RF-W7：后台历史不可读按合同报 state/可重试（只改报告）；等待插话失败日志带请求关联。"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input as wait_input
from agent_py_agent.agent.contracts.error_taxonomy import (
    ERROR_CONTRACTS,
    ErrorCode,
    error_contract,
    tool_failure_taxonomy,
)
from agent_py_agent.agent.contracts.errors import _DOMAIN_CONTRACTS, _build_error_contracts
from agent_py_agent.agent.contracts.recovery import RECOVERY_ACTIONS
from agent_py_agent.agent.conversation.background_history_seed import (
    BackgroundHistoryUnavailableError,
)
from agent_py_agent.agent.runtime_errors import runtime_error_report
from agent_py_agent.cli.gateway_loops import _print_gateway_loop_error
from agent_py_agent.tests._tool_runtime_harness import run_tool_steps
from agent_py_agent.tests.test_wake_attempt_wiring import (
    _attempts,
    _b_wakes,
    _chain_with_message_wake,
    _state,
    _tick_after_backoff,
)

_SOURCE = {"context": "subagents.load_root_index", "error_type": "SubagentRunIndexUnavailable",
           "category": "runtime_error", "error_code": "INDEX_PARTIAL", "sqlite_error_code": 11}


@pytest.mark.parametrize("same_domain", [True, False])
def test_duplicate_error_contract_rejects_whole_registration(same_domain):
    original = error_contract("USER_DISABLED")
    conflict = replace(original, category="state", recommended_action="change_strategy")
    other = error_contract("UNKNOWN_ERROR")
    domains = ((original, other, conflict),) if same_domain else ((original,), (other, conflict))

    with pytest.raises(ValueError, match="USER_DISABLED"):
        _build_error_contracts(domains)

    assert error_contract("USER_DISABLED") is original


def test_error_catalog_matches_domain_contracts_and_public_codes():
    codes = tool_failure_taxonomy()
    assert codes == sorted(contract.code for domain in _DOMAIN_CONTRACTS for contract in domain)
    assert codes == sorted(member.value for member in ErrorCode)
    for domain in _DOMAIN_CONTRACTS:
        for contract in domain:
            assert ERROR_CONTRACTS[contract.code] is error_contract(ErrorCode(contract.code)) is contract
            assert contract.recommended_action in RECOVERY_ACTIONS
            assert contract.category and contract.recovery_hint

    assert error_contract("mcp_config_invalid") is error_contract(ErrorCode.MCP_CONFIG_INVALID)
    assert error_contract("EXTERNAL_UNREGISTERED_FAILURE") is error_contract(ErrorCode.UNKNOWN_ERROR)


def test_emitted_mcp_configuration_error_keeps_specific_recovery():
    from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig
    from agent_py_agent.agent.tooling.mcp_protocol import MCPError
    from agent_py_agent.agent.tooling.runtime_contracts import ToolResult

    with pytest.raises(MCPError) as failure:
        MCPServerConfig.from_mapping("test-server", {"args": []})

    receipt = ToolResult(
        call_id="config-1", tool_name="test-server", status="failed",
        error_code=failure.value.code, effect_outcome="not_started",
    )
    assert receipt.error_code == "MCP_CONFIG_INVALID"
    assert receipt.error_category == "configuration"
    assert receipt.recommended_action == "change_strategy"
    assert receipt.retryable is False
    assert "mcp_servers" in receipt.recovery_hint


def _history_error(count=17):
    errors = [{**_SOURCE, "message": "private user content", "path": "/private/secret",
               "scope_resolution": "/private/secret"} for _ in range(count)]
    return BackgroundHistoryUnavailableError("background history projection is unavailable", load_errors=errors)


def test_t71_history_unavailable_reports_contract_state_recoverable_and_bounded_sources(capsys):
    error = _history_error()
    assert isinstance(error, RuntimeError), "异常基类不变，原 except 子句照常命中"
    note = json.loads(error.__notes__[0].split(": ", 1)[1])
    assert error.load_error_sources == tuple(note["sources"]) and len(error.load_error_sources) == 16

    report = runtime_error_report(error, context="background.history")
    contract = error_contract("BACKGROUND_HISTORY_UNAVAILABLE")
    assert report["category"] == contract.category == "state" and report["recoverable"] is True
    assert report["error_code"] == "BACKGROUND_HISTORY_UNAVAILABLE"
    assert report["model_message"] == contract.recovery_hint
    assert report["load_error_sources"] == [_SOURCE] * 16
    assert "private" not in json.dumps(report, ensure_ascii=False)

    _print_gateway_loop_error("background-main", "worker-1", error)
    line = capsys.readouterr().err.strip()
    assert line.startswith("[gateway-loop-error] ")
    printed = json.loads(line.split(" ", 1)[1])
    assert (printed["category"], printed["recoverable"], printed["error_code"]) == (
        "state", True, "BACKGROUND_HISTORY_UNAVAILABLE")
    assert printed["load_error_sources"][0] == _SOURCE and "private" not in line


def test_t71_only_the_typed_runtime_error_gets_the_state_branch():
    class Impostor(Exception):
        error_code = "BACKGROUND_HISTORY_UNAVAILABLE"

    assert runtime_error_report(RuntimeError("plain"))["category"] == "programmer_bug"
    assert runtime_error_report(Impostor("not a runtime error"))["category"] == "programmer_bug"
    empty = runtime_error_report(BackgroundHistoryUnavailableError("unreadable"))
    assert empty["category"] == "state" and empty["load_error_sources"] == []


def test_t72_history_unavailable_wake_is_not_acknowledged_and_succeeds_after_store_recovers(tmp_path, monkeypatch):
    chain, (wake,) = _chain_with_message_wake(tmp_path, monkeypatch)
    messages = chain.agent.conversation_store.messages

    def outage(*_args, **_kwargs):
        raise OSError("simulated store outage")

    monkeypatch.setattr(messages, "recent_report", outage)
    with pytest.raises(BackgroundHistoryUnavailableError):
        _tick_after_backoff(chain, wake)
    assert [item.wake_signal_id for item in _b_wakes(chain)] == [wake.wake_signal_id], "历史不可读时唤醒不得确认"
    state = _state(chain, wake)
    # 控制流沿用原判定（只改报告）：历史不可读按瞬时不计数，不累计毒丸次数，只按退避重试。
    assert (state.uncounted_reason_code, state.uncounted_count) == ("error:BACKGROUND_HISTORY_UNAVAILABLE", 1)
    assert (state.reason_code, state.same_cause_count, state.total_count) == ("", 0, 0)

    monkeypatch.delattr(messages, "recent_report")  # 存储恢复：回到类上的原方法
    _tick_after_backoff(chain, wake)
    assert _b_wakes(chain) == [], "存储恢复后的重试应当处理并确认原唤醒"
    assert not _attempts(chain).has_ledger(wake.wake_signal_id)


def _round_request(calls):
    return SimpleNamespace(
        agent=SimpleNamespace(config=SimpleNamespace(tool_wait_input_reply_enabled=True)),
        params=SimpleNamespace(consume_pending_turn_input=True, cancellation_token=None, request_id="gwreq-msg-1",
                               run_id="run-7", task_attributes={"conversation_thread_id": "thread-7"}),
        calls=calls,
    )


@pytest.mark.parametrize("call_count", [1, 10])
def test_t7_reply_failure_log_carries_request_correlation(caplog, call_count):
    release = Event()
    expected = object()
    calls = [SimpleNamespace(call_id=f"call-{index}") for index in range(call_count)]
    if call_count > 1:
        calls[1] = SimpleNamespace(call_id="call\nforged=1")

    def reply(_request):
        release.set()
        raise ValueError("synthetic reply failure")

    with caplog.at_level(logging.WARNING, logger=wait_input.__name__):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(lambda: (release.wait(5), expected)[1])
            assert run_tool_steps(wait_input.await_tool_futures_steps, _round_request(calls), [future], input_reply=reply) == [expected]
    (message,) = [record.getMessage() for record in caplog.records
                  if record.getMessage().startswith("TOOL_WAIT_INPUT_REPLY_FAILED ")]
    assert "request_id=gwreq-msg-1 run_id=run-7 thread_id=thread-7 " in message
    if call_count == 1:
        assert "tool_call_id=call-0 " in message
    else:
        assert "tool_call_id=call-0,call?forged?1,call-2,call-3,call-4,call-5,call-6,call-7,+2 " in message
    assert "\n" not in message and "error_type=ValueError" in message


def test_t7_reply_failure_log_without_correlation_fields_stays_safe(caplog):
    release = Event()

    def reply(_request):
        release.set()
        raise ValueError("synthetic reply failure")

    request = SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace(tool_wait_input_reply_enabled=True)),
                              params=SimpleNamespace(consume_pending_turn_input=True, cancellation_token=None))
    with caplog.at_level(logging.WARNING, logger=wait_input.__name__):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(lambda: (release.wait(5), "done")[1])
            assert run_tool_steps(wait_input.await_tool_futures_steps, request, [future], input_reply=reply) == ["done"]
    assert any("request_id=none run_id=none thread_id=none tool_call_id=none " in record.getMessage()
               for record in caplog.records)
