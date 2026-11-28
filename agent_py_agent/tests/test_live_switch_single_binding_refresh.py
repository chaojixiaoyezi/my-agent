"""独立留存进程通过原绑定观察另一个进程的实际参数变更。"""

import subprocess
import sys
from dataclasses import replace

from agent_py_agent.agent.memory_store.retention_apply import execute_retention_plan
from agent_py_agent.agent.memory_store.retention_scan import read_live_extraction_switch
from agent_py_agent.agent.settings import live_switches as live
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.tests.test_mem_wave1_s4_bounded_reads_retention import (
    _NOW,
    _ROWS,
    _old_thread,
    _plan_all,
    _retention_owner,
    _write_curator_state,
)


def _config(tmp_path, monkeypatch):
    host = tmp_path / "host"
    host.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(host))
    monkeypatch.setenv("MY_AGENT_HOME", str(host))
    monkeypatch.delenv("MY_AGENT_CONFIG", raising=False)
    monkeypatch.setattr(live, "_monotonic", lambda: 1234.0)
    path = host / "agent.yaml"
    path.write_text("memory_curator_enabled: false\nmemory_curator_model_profile: aux-profile\n", encoding="utf-8")
    return path, load_config(path)


def test_external_parameter_change_between_plan_and_move(tmp_path, monkeypatch):
    path, config = _config(tmp_path, monkeypatch)
    live.register_live_config(config)
    home, service = _retention_owner(tmp_path, profile="")
    config.retention_scan_slice_ms = 5000
    service = type(service)(home_paths=home, candidates=service.candidates, config=config)
    thread, rows = _old_thread(home, _ROWS)
    _write_curator_state(home, {thread.thread_id: rows[0].message_id})
    report, [action], _ = _plan_all(service)
    assert action.curator_switch.state == "disabled"

    change = subprocess.run(
        [sys.executable, "-I", "-B", "-c", """
import sys
from pathlib import Path
from agent_py_agent.agent.settings.parameter_changes import ChangeOrigin, WritePaths, set_parameter
result = set_parameter(
    "memory_curator_enabled", True, paths=WritePaths(user_path=Path(sys.argv[1])), origin=ChangeOrigin("test"),
)
assert result["ok"], result
""", str(path)],
        check=False, capture_output=True, text=True, timeout=120,
    )
    assert change.returncode == 0, change.stderr
    assert config.memory_curator_enabled is False
    for _ in range(16):
        result = execute_retention_plan(
            home=home, candidates=service.candidates, plan=replace(report, actions=(action,)), now=_NOW, config=config,
        )
        assert action.path.exists(), result.actions
        assert not action.destination.exists()
        if result.actions[0].status != "not_started":
            break
    assert [item.status for item in result.actions] == ["state_changed"]
    assert config.memory_curator_enabled is True


def test_refresh_applies_only_to_requested_binding(tmp_path, monkeypatch):
    path, config = _config(tmp_path, monkeypatch)
    sibling = replace(config)
    live.register_live_config(config)
    live.register_live_config(sibling)
    path.write_text("memory_curator_enabled: true\n", encoding="utf-8")

    assert live.refresh_live_config(config) is True
    assert config.memory_curator_enabled is True
    assert sibling.memory_curator_enabled is False
    assert live.refresh_live_config(config) is False
    assert live.refresh_live_config(sibling) is True


def test_refresh_does_not_register_unbound_config(tmp_path, monkeypatch):
    path, config = _config(tmp_path, monkeypatch)
    path.unlink()

    assert live.refresh_live_config(config) is False
    assert getattr(config, "_live_switch_binding", None) is None


def test_failed_refresh_leaves_binding_unchanged_and_reads_unknown(tmp_path, monkeypatch):
    path, config = _config(tmp_path, monkeypatch)
    live.register_live_config(config)
    path.unlink()

    assert live.refresh_live_config(config) is False
    assert config.memory_curator_enabled is False
    assert read_live_extraction_switch(None, config).state == "unknown"
