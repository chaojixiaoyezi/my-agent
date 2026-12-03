"""保护接班启动的原标记与死亡回收顺序。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_restart_recovery
from agent_py_agent.agent.gateway_parts import restart_service
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.cli import gateway_process, gateway_restart_handover


@pytest.mark.parametrize("transient_failure", [False, True])
def test_background_marker_stays_until_exact_recovery_precedes_generic_startup(tmp_path, monkeypatch, transient_failure):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    old_pid = 42
    marker = restart_service.mark_restart_drained(
        paths, {"request_id": "handoff-r1", "background_resume_refs": [{"lane": "base", "reselect_lane": True}]},
        old_pid=old_pid, old_process_started_at=1.0, active_turns_at_exit=0,
        old_process_identity={"pid": old_pid, "host_id": "fixture", "start_time": 1},
        cleanup_result={"status": "safe_background_handoff", "handover_allowed": True, "predecessor_exit_required": True},
    )
    marker_path = restart_service.restart_completed_path(paths)
    monkeypatch.setattr(gateway_restart_handover, "is_pid_alive", lambda pid: False)
    monkeypatch.setattr(gateway_process, "is_pid_alive", lambda pid: False)
    sequence = []
    agent = SimpleNamespace(config=AgentConfig(), subagents=SimpleNamespace(workspace=tmp_path / "subagents"))

    def recover_handoff(resolved_agent, claimed_marker):
        sequence.append("handoff")
        assert resolved_agent is agent and claimed_marker == marker
        assert read_json_file(marker_path) == marker
        if transient_failure:
            raise TimeoutError("original handoff store lock busy")
        return {"recovered": [], "rejected": []}

    def stale_attempts(resolved_agent):
        sequence.append("generic")
        assert resolved_agent is agent and not marker_path.exists()
        return {"count": 0, "error": None, "unidentified": []}

    monkeypatch.setattr(background_restart_recovery, "recover_background_handoff", recover_handoff)
    monkeypatch.setattr(gateway_process, "_recover_gateway_stale_attempts", stale_attempts)
    if transient_failure:
        with pytest.raises(TimeoutError, match="handoff store lock busy"):
            gateway_process._cmd_gateway_run_setup(agent, paths)
        assert sequence == ["handoff"] and read_json_file(marker_path) == marker
        assert not paths.pid.exists()
    else:
        gateway_process._cmd_gateway_run_setup(agent, paths)
        assert sequence == ["handoff", "generic"]
        assert paths.pid.exists() and not marker_path.exists()
