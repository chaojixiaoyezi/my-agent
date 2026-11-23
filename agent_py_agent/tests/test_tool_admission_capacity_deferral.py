"""S1-5（V2-W4 第 1 条）：工具前账本求值被运行库拒绝时分型为 not_started，handler 不执行。

只有异常自证 not_started 的拒绝才转换；效果未知的拒绝与其他异常仍走原来的通用分支。
"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.agent_core import tool_runtime_ledger
from agent_py_agent.agent.agent_core.tool_call_runtime import (
    ToolCallRuntimeRequest,
    execute_traced_tool_call,
)
from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallExecuteParams
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    RuntimeDatabaseRecoveryRequired,
)
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.tests.test_plugin_event_gateway import event_warning_log, gateway
from agent_py_agent.tests.test_plugin_event_runtime import _params
from agent_py_agent.tests.test_tool_runtime_unification import _CountingTool

_FIXTURES = (gateway, event_warning_log)


def _execute(agent, monkeypatch, error):
    def refuse(_store, _run_id):
        raise error

    monkeypatch.setattr(tool_runtime_ledger, "_runtime_tool_rate_limit_rows", refuse)
    tool = _CountingTool()
    params = _params(agent, tool)
    call = ToolCall(call_id="s15-call", tool_name=tool.model_spec.name, arguments={"value": "s15"},
                    source_protocol="native", schema_hash=tool.model_spec.schema_hash,
                    run_id=params.run_id, turn_id="s15-turn", attempt_id=params.attempt_id)
    execution = execute_traced_tool_call(ToolCallRuntimeRequest(agent, ToolCallExecuteParams(params, 1, 1, call), call))
    return execution, tool, params


def test_capacity_refusal_before_the_tool_is_typed_not_started(gateway, monkeypatch):
    agent, _paths, _server, _events = gateway
    refusal = RuntimeDatabaseDeferred("sqlite_connection_capacity_database",
                                      effect_scope="database_connection_admission", effect_outcome="not_started")
    execution, tool, params = _execute(agent, monkeypatch, refusal)
    result = execution.result
    assert (result.ok, result.error_code, result.effect_outcome, result.handler_executed, result.failure_stage) == (
        False, "RUNTIME_DB_RECOVERY_DEFERRED", "not_started", False, "runtime_gate")
    assert tool.executions == 0
    body = json.loads(result.output)
    assert body["retryable"] is True and body["reason"] == "sqlite_connection_capacity_database"
    assert "INTERNAL_ERROR" not in result.output
    assert result.metadata["reported_error_code"] == "RUNTIME_DB_RECOVERY_DEFERRED"
    assert execution.decision.reason_codes == ("RUNTIME_DB_RECOVERY_DEFERRED",)
    # 未执行的调用不消费一次性键，退避后可原样重试。
    assert params.one_shot_tool_calls == set()


def test_recovery_required_before_the_tool_keeps_its_own_code(gateway, monkeypatch):
    agent, _paths, _server, _events = gateway
    refusal = RuntimeDatabaseRecoveryRequired("schema_damaged", effect_outcome="not_started")
    execution, tool, _params_ = _execute(agent, monkeypatch, refusal)
    result = execution.result
    assert (result.error_code, result.effect_outcome, result.handler_executed) == (
        "RUNTIME_DB_RECOVERY_REQUIRED", "not_started", False)
    assert json.loads(result.output)["retryable"] is False and tool.executions == 0


@pytest.mark.parametrize("error", [
    RuntimeDatabaseDeferred("connection_generation_conflict"),
    ValueError("fixture: boundary bug"),
], ids=["unknown-outcome-deferral", "other-exception"])
def test_unproven_refusals_keep_the_original_path(gateway, monkeypatch, error):
    agent, _paths, _server, _events = gateway
    with pytest.raises(type(error)):
        _execute(agent, monkeypatch, error)
