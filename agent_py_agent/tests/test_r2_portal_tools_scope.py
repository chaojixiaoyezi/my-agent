"""用无副作用的测试工具核验受托只读的正式执行接线。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_call_runtime import (
    ToolCallRuntimeRequest,
    execute_traced_tool_call,
    guarded_tool_call_result,
)
from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallExecuteParams
from agent_py_agent.agent.agent_core.tool_only_execution import _tool_only_params
from agent_py_agent.agent.tooling.executor import ToolExecutor, ToolExecutorRequest
from agent_py_agent.agent.tooling.models import EffectResolverPolicy, ToolInputPolicy
from agent_py_agent.tests.test_plugin_event_gateway import gateway
from agent_py_agent.tests.test_plugin_event_runtime import _params
from agent_py_agent.tests.test_tool_runtime_unification import _call, _CountingTool, _snapshot
from agent_py_agent.tests.test_w3_w6_foreground_tool_loop import _tool_loop_params

_FIXTURES = (gateway,)


class _ApprovalMustNotRun:
    def decide(self, request):
        pytest.fail(f"受托范围拒绝应先于策略裁决：{request.call.tool_name}")


def _test_tool(default=None, *, writes_workspace=False, default_effect="read_only"):
    tool = _CountingTool()
    if default is not None:
        tool.runtime_policy = replace(
            tool.runtime_policy,
            effect_resolver=EffectResolverPolicy(default_effect, by_parameter=(
                ("value", (("change", "mutating"), ("view", "read_only"))),
            )),
            input_policy=ToolInputPolicy(safe_parameter_defaults=(("value", default),)),
            mutates_workspace=writes_workspace,
            promotes_task=True,
        )
    return tool


@pytest.mark.parametrize("writes_workspace", [False, True])
def test_executor_rejects_frozen_default_or_workspace_write_before_approval(tmp_path, writes_workspace):
    default = "view" if writes_workspace else "change"
    tool = _test_tool(default, writes_workspace=writes_workspace)
    call = _call(tool, {})
    request = ToolExecutorRequest(
        call, _snapshot(tool), tmp_path,
        trusted_run_context={"delegated_read_only": True},
    )

    execution = ToolExecutor(policy=_ApprovalMustNotRun()).execute(request)

    assert execution.call.arguments == {"value": default}
    assert execution.result.error_code == "DELEGATED_SCOPE_DENIED"
    assert execution.result.effect_outcome == "not_started"
    assert execution.result.handler_executed is False
    assert execution.result.failure_stage == "authorization"
    assert execution.decision.evidence["mutates_workspace"] is writes_workspace
    assert execution.decision.evidence["delegated_effect"] == ("read_only" if writes_workspace else "mutating")
    assert tool.executions == 0


def test_executor_requires_a_declaration_and_scope_resets_in_worker(tmp_path):
    tool = _test_tool()
    call = _call(tool, {"value": "view"})
    snapshot = _snapshot(tool)
    executor = ToolExecutor()
    missing = ToolExecutorRequest(
        replace(call, tool_name="unavailable_tool"), snapshot, tmp_path,
        trusted_run_context={"delegated_read_only": True},
    )
    ordinary = ToolExecutorRequest(call, snapshot, tmp_path)

    # 同一 lane worker 相继处理独立请求，第二次执行前还原常规模型上下文。
    with ThreadPoolExecutor(max_workers=1) as lane:
        denial = lane.submit(executor.execute, missing).result(timeout=10).result
        assert (denial.error_code, denial.effect_outcome, denial.handler_executed) == (
            "DELEGATED_SCOPE_DENIED", "not_started", False,
        )
        from agent_py_agent.agent.tooling.delegated_scope import is_delegated_read_only

        assert lane.submit(is_delegated_read_only).result(timeout=10) is False
        allowed = lane.submit(executor.execute, ordinary).result(timeout=10).result
    assert allowed.ok and tool.executions == 1


def test_read_only_handler_keeps_scope_for_its_nested_executor(tmp_path):
    inner = _test_tool("change")
    child_request = ToolExecutorRequest(
        _call(inner, {}), _snapshot(inner), tmp_path, trusted_run_context={"delegated_read_only": False},
    )
    child_result = []

    class _ReadOnlyCaller(_CountingTool):
        def execute(self, params):
            child_result.append(ToolExecutor(policy=_ApprovalMustNotRun()).execute(child_request).result)
            return super().execute(params)

    outer = _ReadOnlyCaller()
    request = ToolExecutorRequest(
        _call(outer, {"value": "view"}), _snapshot(outer), tmp_path,
        trusted_run_context={"delegated_read_only": True},
    )

    allowed = ToolExecutor().execute(request).result

    assert allowed.ok and outer.executions == 1
    [denied] = child_result
    assert (denied.error_code, denied.effect_outcome, denied.handler_executed) == (
        "DELEGATED_SCOPE_DENIED", "not_started", False,
    )
    assert inner.executions == 0


def test_runtime_fields_clear_pending_source_for_delegation_only():
    original = object()
    ordinary, ordinary_tool_loop = _tool_loop_params(RunParams(pending_turn_input_source=original))
    delegated, delegated_tool_loop = _tool_loop_params(
        RunParams(pending_turn_input_source=original, delegated_read_only=True),
    )
    assert ordinary.pending_turn_input_source is original
    assert ordinary_tool_loop.pending_turn_input_source is original
    assert ordinary_tool_loop.consume_pending_turn_input
    assert delegated.delegated_read_only and delegated.pending_turn_input_source is None
    assert delegated_tool_loop.delegated_read_only and delegated_tool_loop.pending_turn_input_source is None
    assert not delegated_tool_loop.consume_pending_turn_input
    host_tool_loop = _tool_only_params(
        RunParams(delegated_read_only=True), delegated.tool_runtime_snapshot, None, "echo_tool",
    )
    assert host_tool_loop.delegated_read_only and not host_tool_loop.consume_pending_turn_input


def test_traced_tool_scope_preserves_ordinary_read_and_skips_task_promotion(gateway, monkeypatch):
    from agent_py_agent.agent.agent_core import tool_call_runtime

    agent, _paths, _server, _events = gateway
    tool = _test_tool("change")
    params = replace(_params(agent, tool), delegated_read_only=True)
    call = replace(_call(tool, {}), run_id=params.run_id, attempt_id=params.attempt_id)
    traced = ToolCallRuntimeRequest(agent, ToolCallExecuteParams(params, 1, 1, call), call)
    direct_call = replace(call, arguments={"value": "change"})
    direct = ToolCallRuntimeRequest(agent, ToolCallExecuteParams(params, 1, 1, direct_call), direct_call)

    def unexpected_promotion(_request):
        pytest.fail("受托只读请求不进入任务晋升")

    monkeypatch.setattr(tool_call_runtime, "_promote_conversation_task_for_work_tool", unexpected_promotion)
    guard = guarded_tool_call_result(direct)
    assert (guard.error_code, guard.effect_outcome, guard.handler_executed) == (
        "DELEGATED_SCOPE_DENIED", "not_started", False,
    )
    denied = execute_traced_tool_call(traced).result
    assert (denied.error_code, denied.effect_outcome, denied.handler_executed) == (
        "DELEGATED_SCOPE_DENIED", "not_started", False,
    )
    assert tool.executions == 0

    # “view” 走相同对象的正式 Registry/ActionPolicy，不能因同工具具有其它写动作而误拒。
    read_call = replace(call, arguments={"value": "view"})
    allowed = execute_traced_tool_call(
        ToolCallRuntimeRequest(agent, ToolCallExecuteParams(params, 1, 2, read_call), read_call),
    ).result
    assert allowed.ok, allowed.output
    assert tool.executions == 1
