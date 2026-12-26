"""生产车道读口计数，安静复查后立即换入磁盘新事实。"""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import cache_freshness, step_looks
from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts import stop_convergence as stops
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests import test_hist_receipts as receipts
from agent_py_agent.tests.test_hist_quiet import _history
from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

KEPT_VIEW = False
OWNERS = pytest.mark.parametrize("relative", ("local/main", "providers/feishu/users/quiet"))
HISTORY = pytest.mark.parametrize("count", (45_000, 450_000))


@OWNERS
@HISTORY
def test_planner_disk_and_missing_sources(tmp_path, monkeypatch, relative, count, capsys):
    home = tmp_path / "owners" / relative
    _history(home, count)
    root = home / "workspace/runtime/workspaces/current/conversations"
    root.mkdir(parents=True)
    past = time.time() - 60
    for name in ("wake_queue/urgent", "wake_queue/normal"):
        directory = root / name
        directory.mkdir(parents=True)
        os.utime(directory, (past, past))
    clock = SimpleNamespace(time=lambda: time.time() + 10, time_ns=lambda: time.time_ns() + 10_000_000_000)
    monkeypatch.setattr(cache_freshness, "time", clock)

    def glance():
        with step_looks.one_step():
            return discovery.owner_wake_schedule(home, relative, root)

    assert glance() == (True, False, None)
    result, calls = _file_operations(monkeypatch, glance)
    assert result == (True, False, None)
    with capsys.disabled():
        print("planner", relative, count, dict(calls), flush=True)
    signal = WakeSignal("wake-cross", "t", reason="session_message", created_at=1)
    (root / "wake_queue/urgent/wake-cross.json").write_text(json.dumps(signal.to_dict()))
    assert glance() == (True, True, None)
    assert calls["connect"] == 0 and sum(calls.values()) <= 8


@pytest.mark.parametrize("count", (2000, 20_000))
def test_retention_damaged_and_registered(tmp_path, monkeypatch, count, capsys):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for directory in ("control_operations", "stop_obligations"):
        (paths.root / directory).mkdir(parents=True)
    for i in range(count):
        receipts._store(paths, receipts._receipt(i))
    clock = SimpleNamespace(time=lambda: receipts._NOW, monotonic=time.monotonic)
    for module in (ops, stops, loops):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(stops, "_INDEXES", {})
    waiting = receipts._waiting(paths, count)
    name = waiting.operation_id
    assert stops.due_stop_obligations(paths)[0]
    stops.mark_stop_obligation_state(paths, name, receipts._NOW - receipts.DAY, manifest=waiting.stop_manifest)
    stops.defer_stop_obligation(paths, name, now=receipts._NOW, quiet_until=math.inf)
    registration = paths.root / "stop_obligations" / (name + ".json")
    os.utime(registration.parent, (30, 30))
    broken = replace(receipts._receipt(count + 1), updated_at=receipts._NOW - 9 * receipts.DAY)
    leaf = receipts._store(paths, broken)
    leaf.write_text("{")
    os.utime(leaf, (30, 30))
    receipts._settle_directory(paths)
    assert receipts._pass(paths) == 0
    proof = ops._CONTROL_RETENTION_PROOFS[paths.root]
    assert proof.registration_stamp and leaf.name in proof.recheck
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=AgentConfig(
        gateway_control_operation_retention_days=7, retention_scan_slice_entries=128, retention_scan_slice_ms=75))
    dispatcher._next_connection_budget_log_at = math.inf
    try:
        with receipts._fs_calls() as calls:
            assert not dispatcher._retain_control_operations_once()["budget_exhausted"]
        with capsys.disabled():
            print("retention", count, dict(calls), flush=True)
        leaf.write_text(json.dumps(broken.to_dict()))
        dispatcher._retain_control_operations_once()
        assert not leaf.exists() and registration.exists()
        receipts._settle_directory(paths)
        receipts._pass(paths)
        registration.unlink()
        assert dispatcher._control_receipt_pause(paths, 7, receipts._NOW) is None
        assert calls.total() == 3
    finally:
        receipts._cold(paths)
