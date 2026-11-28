"""受托会话可观察 Gateway；宿主重启必须由管理员在原会话发起。"""
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.tooling import gateway_restart_tool
from agent_py_agent.agent.tooling.delegated_scope import (
    delegated_read_only_scope,
    delegated_tool_denial,
)
from agent_py_agent.agent.tooling.executor import ToolExecutor, ToolExecutorRequest
from agent_py_agent.agent.tooling.gateway_status import GatewayStatusTool
from agent_py_agent.agent.tooling.tool_program import ToolProgramTool
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    execute_canonical_test_call,
    runtime_snapshot_for_tools,
)
from agent_py_agent.tests.test_gateway_restart_tool import _agent


@pytest.fixture
def guarded_agent(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    probe = Mock(side_effect=AssertionError("拒绝受托重启时不得接触宿主进程或重启请求"))
    for name in ("hosting_gateway_pid", "gateway_paths", "_requester", "submit_restart_request"):
        monkeypatch.setattr(gateway_restart_tool, name, probe)
    yield agent
    probe.assert_not_called()


def _request(root, snapshot, *, delegated):
    call = canonical_test_call(snapshot, "restart_gateway", {"reason": "维护"})
    return ToolExecutorRequest(call, snapshot, root, trusted_run_context={"delegated_read_only": delegated})


def test_delegated_snapshot_hides_restart_before_action_policy(guarded_agent, tmp_path):
    with delegated_read_only_scope(True):
        snapshot = guarded_agent.tools.runtime_snapshot(run_id="delegated")
        assert "restart_gateway" not in snapshot.available_tool_names
        assert any(name == "restart_gateway" and code == "DELEGATED_SCOPE_DENIED"
                   for name, code, _ in snapshot.unavailable_tools)
        assert GatewayStatusTool(guarded_agent).availability().available
        assert "gateway_status" in snapshot.available_tool_names
    policy = Mock()
    result = ToolExecutor(policy=policy).execute(_request(tmp_path, snapshot, delegated=True)).result
    assert (result.error_code, result.effect_outcome, result.handler_executed) == (
        "DELEGATED_SCOPE_DENIED", "not_started", False,
    )
    policy.decide.assert_not_called()
    admin_snapshot = guarded_agent.tools.runtime_snapshot()
    assert "restart_gateway" in admin_snapshot.available_tool_names
    for runtime in admin_snapshot.runtimes:
        if delegated_tool_denial(runtime, {}) is None:
            assert runtime.runtime_policy.allow_delegated_read_only is True
            assert runtime.runtime_policy.mutates_workspace is False


def test_nested_call_rechecks_host_grant_in_prefrozen_snapshot(guarded_agent, tmp_path):
    tool = gateway_restart_tool.RestartGatewayTool(guarded_agent)
    frozen = runtime_snapshot_for_tools({"restart_gateway": tool})
    assert "restart_gateway" in frozen.available_tool_names
    policy = Mock()
    with delegated_read_only_scope(True):
        result = ToolExecutor(policy=policy).execute(_request(tmp_path, frozen, delegated=False)).result
        direct = tool.execute({"reason": "维护"})
    policy.decide.assert_not_called()
    assert (result.error_code, result.effect_outcome, result.handler_executed) == (
        "DELEGATED_SCOPE_DENIED", "not_started", False,
    )
    assert (direct.error_code, direct.effect_outcome) == ("DELEGATED_SCOPE_DENIED", "not_started")


@pytest.mark.parametrize("delegated", [True, False])
def test_read_only_program_never_dispatches_host_control(guarded_agent, tmp_path, delegated):
    tools = {"restart_gateway": gateway_restart_tool.RestartGatewayTool(guarded_agent),
             "tool_program": ToolProgramTool(lambda: True)}
    result = execute_canonical_test_call(
        tmp_path, tools=tools, tool_name="tool_program", trusted_run_context={"delegated_read_only": delegated},
        arguments={"steps": [{"id": "control", "tool": "restart_gateway", "arguments": {"reason": "维护"}}]},
    ).result
    assert (result.error_code, result.effect_outcome) == ("TOOL_PROGRAM_INCOMPLETE", "not_started")
    program = result.metadata["handler_details"]["program"]
    assert program["calls"] == [] and program["stats"]["tool_calls"] == 0
