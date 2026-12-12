"""Regression tests for Issue #192: single-binding live-switch refresh in retention_scan."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from agent_py_agent.agent.memory_store.retention_scan import (
    conversation_extraction_proof_current,
    read_live_extraction_switch,
)
from agent_py_agent.agent.settings import live_switches as live
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.tests.test_mem_wave1_s4_bounded_reads_retention import (
    _ROWS,
    _old_thread,
    _plan_all,
    _retention_owner,
    _write_curator_state,
)


def _setup_bound_config(tmp_path, monkeypatch):
    host = tmp_path / "host"
    host.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(host))
    monkeypatch.setenv("MY_AGENT_HOME", str(host))
    monkeypatch.delenv("MY_AGENT_CONFIG", raising=False)
    # Keep monotonic constant so tests verify synchronous refresh bypasses the 0.5s cache window.
    monkeypatch.setattr(live, "_monotonic", lambda: 2000.0)
    path = host / "agent.yaml"
    path.write_text("memory_curator_enabled: false\nmemory_curator_model_profile: aux-profile\n", encoding="utf-8")
    return path, load_config(path)


def _cross_process_set_curator(path, value: bool) -> None:
    repo_root = str(Path(__file__).resolve().parents[2])
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            (
                "import sys; from pathlib import Path; "
                "sys.path.insert(0, sys.argv[3]); "
                "from agent_py_agent.agent.settings.parameter_changes import ChangeOrigin, WritePaths, set_parameter; "
                "res = set_parameter('memory_curator_enabled', sys.argv[2] == 'true', "
                "paths=WritePaths(user_path=Path(sys.argv[1])), origin=ChangeOrigin('test')); "
                "assert res['ok'], res"
            ),
            str(path),
            "true" if value else "false",
            repo_root,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr


def test_curator_extraction_enabled_picks_up_cross_process_update_on_single_binding(tmp_path, monkeypatch):
    path, config = _setup_bound_config(tmp_path, monkeypatch)
    sibling = replace(config)
    live.register_live_config(config)
    live.register_live_config(sibling)
    home, _service = _retention_owner(tmp_path, profile="")

    live.refresh_live_config(config)
    assert read_live_extraction_switch(home, config).state == "disabled"
    assert config.memory_curator_enabled is False

    _cross_process_set_curator(path, True)

    live.refresh_live_config(config)
    assert read_live_extraction_switch(home, config).state == "enabled"
    assert config.memory_curator_enabled is True
    assert sibling.memory_curator_enabled is False


def test_conversation_extraction_proof_current_refreshes_within_staleness_window(tmp_path, monkeypatch):
    path, config = _setup_bound_config(tmp_path, monkeypatch)
    live.register_live_config(config)
    home, service = _retention_owner(tmp_path, profile="")
    config.retention_scan_slice_ms = 5000
    service = type(service)(home_paths=home, candidates=service.candidates, config=config)
    thread, rows = _old_thread(home, _ROWS)
    _write_curator_state(home, {thread.thread_id: rows[0].message_id})
    _report, [action], _ = _plan_all(service)
    assert action.curator_switch.state == "disabled"

    _cross_process_set_curator(path, True)
    assert config.memory_curator_enabled is False

    root = Path(home.owner_home_dir) / "conversations"
    assert conversation_extraction_proof_current(home, config, action, root, thread) is False
    assert config.memory_curator_enabled is True


def test_refresh_live_config_handles_missing_or_cleared_binding(tmp_path, monkeypatch):
    path, config = _setup_bound_config(tmp_path, monkeypatch)
    assert live.refresh_live_config(None) is False
    assert live.refresh_live_config(config) is False

    live.register_live_config(config)
    delattr(config, "_live_switch_binding")
    assert live.refresh_live_config(config) is False

    fresh_cfg = load_config(path)
    live.register_live_config(fresh_cfg)
    fresh_cfg.config_path = str(tmp_path / "other.yaml")
    assert live.refresh_live_config(fresh_cfg) is False
