"""TUI 本机 Gateway 审批写回冲突时显示原因，不在本地结清审批。"""
from agent_py_agent.agent.conversation.agent_control import AgentControlError
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.tests.test_gateway_agent_control_service import _child_approval_request


def test_local_gateway_conflict_surfaces_without_settling_permission():
    runtime = TuiRuntime('owner-session')
    permission = _child_approval_request('local-gateway')
    controller = runtime.command_permission_controller('local-gateway')

    def conflicting_write(_request, _decision):
        raise AgentControlError(409, 'APPROVAL_DECISION_CONFLICT', '审批已有不同决定。')

    controller.configure_gateway_sink(conflicting_write)
    controller.open(permission)
    assert not runtime.resolve_permission(permission.permission_id, 'denied')
    assert runtime.notice() == '审批已有不同决定。'
    assert runtime.store.snapshot().permission.permission_id == permission.permission_id
