"""控制回执在原操作锁内写入，真实写入故障保留原异常和已落盘的事实。"""
import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_gateway_control_operation import _command, _scope


@pytest.mark.parametrize("commit_before_error", [False, True])
def test_io_error_keeps_original_object_and_actual_partial(tmp_path, monkeypatch, commit_before_error):
    agent = SimpleAgent(AgentConfig(model_backend="echo"), tmp_path)
    paths = gateway_paths(agent)
    scope = _scope(message_id="write-failure")
    command = "/verbose on"
    operation, _ = ops.gateway_control_operation_identity(scope, command)
    path = ops.gateway_control_operation_path(paths, operation)
    physical = OSError("受控回执写入错误")
    original = ops.write_json_file_atomic
    visits = []

    def fail(target, payload, *args, **kwargs):
        assert target == path and payload["state"] == "prepared"
        with ops.try_gateway_control_operation_transition(paths, operation) as acquired:
            assert not acquired
        visits.append(target)
        if commit_before_error:
            original(target, payload, *args, **kwargs)
        raise physical

    monkeypatch.setattr(ops, "write_json_file_atomic", fail)
    with pytest.raises(OSError) as observed:
        ops.execute_gateway_control_operation(agent, paths, _command(command), scope, command_text=command)
    assert observed.value is physical and visits == [path]
    assert path.exists() is commit_before_error
    if commit_before_error:
        assert ops.read_gateway_control_operation(paths, operation, read_only=True).state == 'prepared'
