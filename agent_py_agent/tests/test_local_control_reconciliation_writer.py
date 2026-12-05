"""单 Gateway 对已执行的控制操作只结算原回执。"""
import pytest

from agent_py_agent.agent.conversation.agent_tool_approval import wait_for_agent_tool_approval
from agent_py_agent.agent.conversation.control_commands import ConversationControlResult
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts import private_approval_control as private
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_gateway_control_operation import _command, _scope
from agent_py_agent.tests.test_private_approval_decision import local_approval_case, post


@pytest.mark.parametrize('delivery', ['accepted', 'rejected', 'unknown', None])
def test_actual_local_reconcile_only_consumes_original_result(delivery, tmp_path, monkeypatch):
    agent = SimpleAgent(AgentConfig(model_backend="echo"), tmp_path)
    paths = gateway_paths(agent)
    text = '/btw 继续检查'
    calls = []

    def failed_effect(*_args, control_activity):
        calls.append('effect')
        raise OSError('受控投递错误')

    def reconcile(*_args):
        calls.append('reconcile')
        if delivery is not None:
            return ConversationControlResult('steer', delivery != 'rejected', '原投递状态', delivery_status=delivery)
        return None

    monkeypatch.setattr(ops, 'execute_gateway_conversation_control', failed_effect)
    monkeypatch.setattr(ops, 'reconcile_gateway_steer_delivery', reconcile)
    receipt = ops.execute_gateway_control_operation(agent, paths, _command(text), _scope(), command_text=text)
    assert calls == ['effect', 'reconcile']
    if delivery is None:
        assert receipt.state == 'terminal_unknown'
    else:
        assert receipt.state == 'completed' and receipt.result['delivery_status'] == delivery
        assert receipt.result['ok'] is (delivery != 'rejected')
    assert ops.read_gateway_control_operation(paths, receipt.operation_id, read_only=True) == receipt


@pytest.mark.parametrize('decision', ['approved', 'denied'])
def test_actual_local_private_reconcile_preserves_original_unknown_edges(tmp_path, monkeypatch, decision):
    with local_approval_case(tmp_path) as (world, server, handle, body):
        status, result = post(server, {**body, 'decision': decision})
        assert status == 200 and result['ok']
        operation = result['operation_id']
        assert wait_for_agent_tool_approval(handle).decision == decision

        def unavailable(*args, **kwargs):
            raise FileNotFoundError('受控观察暂不可用')

        with monkeypatch.context() as patch:
            patch.setattr(private, '_permission_record', unavailable)
            first = ops.reconcile_gateway_control_operation(world.agent, world.paths, operation)
            assert first.state == 'terminal_unknown'
            again = ops.reconcile_gateway_control_operation(world.agent, world.paths, operation)
            assert again.state == 'terminal_unknown'
        settled = ops.reconcile_gateway_control_operation(world.agent, world.paths, operation)
        assert settled.state == 'completed' and settled.result['details']['decision'] == decision
        assert ops.read_gateway_control_operation(world.paths, operation, read_only=True) == settled
