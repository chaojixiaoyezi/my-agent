"""Tests for dispatch-cut 05: single-pass DueIndex.page and stop_convergence idle early return."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts import (
    _due_waker_index,
    control_operation_service,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.tests.support.directory_clock import wait_for_later_tick


def _write_stop_obligation(paths, op_id: str, *, owner_id: str, channel: str, noted_at: float) -> Path:
    ob_path = paths.root / "stop_obligations" / f"{op_id}.json"
    ob_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ob_path.write_text(
        json.dumps(
            {
                "schema_version": "gateway_stop_obligation.v1",
                "operation_id": op_id,
                "noted_at": noted_at,
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    ctrl_path = paths.root / "control_operations" / f"{op_id}.json"
    ctrl_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ctrl_path.write_text(
        json.dumps(
            {
                "schema_version": "gateway_control_operation.v1",
                "operation_id": op_id,
                "command_kind": "stop",
                "state": "completed",
                "updated_at": noted_at,
                "scope": {"channel": channel, "conversation_id": f"conv-{op_id}", "user_id": owner_id},
                "result": {"ok": True},
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return ob_path


def _make_stop_env(tmp_path: Path):
    gw_root = tmp_path / "gateway"
    gw_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = gateway_paths_from_root(gw_root)
    for folder in (paths.inbox, paths.processing, paths.terminal, paths.root / "stop_obligations", paths.root / "control_operations"):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    agent = SimpleNamespace(config=AgentConfig())
    return paths, agent


def test_stop_convergence_equivalence_writes_renames_and_deletions(tmp_path):
    paths, agent = _make_stop_env(tmp_path)
    now = time.time()

    # Empty obligations -> wait is None.
    assert control_operation_service.drain_stop_obligations(agent, paths) is None

    # (1) Write obligations for both local/main TUI and a Feishu user owner.
    p_tui = _write_stop_obligation(paths, "stop-tui-1", owner_id="local/main", channel="tui", noted_at=now - 5.0)
    p_feishu = _write_stop_obligation(paths, "stop-feishu-1", owner_id="feishu-user-syn-01", channel="feishu", noted_at=now - 5.0)

    # First discovery makes them due; completed control ops settle and unlink both obligations.
    wait = control_operation_service.drain_stop_obligations(agent, paths)
    assert wait is None
    assert not p_tui.exists()
    assert not p_feishu.exists()

    # (2) Write future-deferred obligation, then add a new file via rename -> directory mtime invalidates DueIndex.
    wait_for_later_tick(paths.root / "stop_obligations")
    _write_stop_obligation(paths, "stop-tui-2", owner_id="local/main", channel="tui", noted_at=now - 1.0)
    stop_convergence.due_stop_obligations(paths)
    with stop_convergence._LOCK:
        idx = stop_convergence._INDEXES[stop_convergence._root_key(paths)]
        idx.records["stop-tui-2"]["next_check_at"] = now + 60.0
    wait_future = control_operation_service.drain_stop_obligations(agent, paths)
    assert wait_future is not None and 50.0 < wait_future <= 61.0

    # Rename a new obligation into stop_obligations/ -> must be discovered immediately, no stale empty page.
    staged = paths.root / "staged-stop.json"
    staged.write_text(
        json.dumps({"schema_version": "gateway_stop_obligation.v1", "operation_id": "stop-feishu-2", "noted_at": now}),
        encoding="utf-8",
    )
    wait_for_later_tick(paths.root / "stop_obligations")
    os.replace(staged, paths.root / "stop_obligations" / "stop-feishu-2.json")
    page, _ = stop_convergence.due_stop_obligations(paths)
    assert "stop-feishu-2" in page

    # (3) Deletion of obligation file removes it on next rescan.
    (paths.root / "stop_obligations" / "stop-tui-2.json").unlink()
    (paths.root / "stop_obligations" / "stop-feishu-2.json").unlink()
    with stop_convergence._LOCK:
        stop_convergence._INDEXES[stop_convergence._root_key(paths)].dirty = True
    assert stop_convergence.due_stop_obligations(paths) == ([], None)


def test_stop_convergence_regression_guard_single_pass_due_index_and_idle_early_return(tmp_path, monkeypatch):
    paths, agent = _make_stop_env(tmp_path)
    now = time.time()
    _write_stop_obligation(paths, "stop-tui-idle", owner_id="local/main", channel="tui", noted_at=now - 1.0)
    stop_convergence.due_stop_obligations(paths)
    with stop_convergence._LOCK:
        idx = stop_convergence._INDEXES[stop_convergence._root_key(paths)]
        idx.records["stop-tui-idle"]["next_check_at"] = now + 120.0

    # Spy on next_stop_obligation_seconds and _due_waker_index.next_wait.
    next_sec_calls = [0]
    real_next_sec = stop_convergence.next_stop_obligation_seconds

    def spy_next_sec(*args, **kwargs):
        next_sec_calls[0] += 1
        return real_next_sec(*args, **kwargs)

    next_wait_calls = [0]
    real_next_wait = _due_waker_index.next_wait

    def spy_next_wait(*args, **kwargs):
        next_wait_calls[0] += 1
        return real_next_wait(*args, **kwargs)

    monkeypatch.setattr(stop_convergence, "next_stop_obligation_seconds", spy_next_sec)
    monkeypatch.setattr(_due_waker_index, "next_wait", spy_next_wait)

    wait = control_operation_service.drain_stop_obligations(agent, paths)
    assert wait is not None and 100.0 < wait <= 121.0
    assert next_sec_calls[0] == 0, f"expected 0 next_stop_obligation_seconds calls when page empty, got {next_sec_calls[0]}"
    assert next_wait_calls[0] == 0, f"expected 0 DueIndex next_wait second-pass calls, got {next_wait_calls[0]}"


def test_stop_wait_accounts_for_elapsed_discovery(tmp_path, monkeypatch):
    paths, agent = _make_stop_env(tmp_path)
    now = time.time()
    _write_stop_obligation(paths, "deferred", owner_id="local/main", channel="tui", noted_at=now)
    stop_convergence.due_stop_obligations(paths, now=now)
    with stop_convergence._LOCK:
        index = stop_convergence._INDEXES[stop_convergence._root_key(paths)]
        index.records["deferred"]["next_check_at"] = now + 0.05
        index.dirty = True
    clock = [now]
    names = stop_convergence._obligation_names

    def discover(directory):
        result = names(directory)
        clock[0] += 0.1
        return result

    monkeypatch.setattr(stop_convergence, "_obligation_names", discover)
    monkeypatch.setattr(stop_convergence, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    assert control_operation_service.drain_stop_obligations(agent, paths) == 0.0
