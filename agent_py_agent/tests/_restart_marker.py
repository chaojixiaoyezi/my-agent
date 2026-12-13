"""同进程交接测试只替换原代存活观察，不允许退回 PID 判定。"""
from agent_py_agent.agent.gateway_parts import daemon_metadata, restart_service


def consume_for_generation(monkeypatch, context, *, alive):
    def observe(identity):
        assert identity == context.process_identity
        return alive

    def unexpected_pid_check(_pid):
        raise AssertionError("带进程出生身份的标记不应只检查 PID")

    with monkeypatch.context() as patch:
        patch.setattr(daemon_metadata, "process_identity_is_live", observe)
        return restart_service.consume_restart_marker(context.paths, old_pid_alive=unexpected_pid_check)
