"""Verify one-pass fail-closed deferral and next-pass self-healing when a run is packed mid-read.

When the retention pin slice uses up its budget inside _read(runs/<day>/<key>/work/state.json) and
the run page packs that settled run directory on the same tick:
1. Pass 1 fails closed on the next slice (MEMORY_RETENTION_PIN_SOURCE_UNREADABLE,
   status="policy_unavailable", deferred_reason="retention_not_safe", retention_scan_partial=False),
   closes and unregisters the interrupted pin projection, deletes nothing on Pass 1, and finishes
   its remaining storage reconciliation slices cleanly.
2. Pass 2 (the next due daily pass) starts a fresh pin projection, completes with status="success"
   and no load_errors or deferral, and reclaims expired unreferenced tasks.
"""
from __future__ import annotations

import json
import os
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.memory_store.retention_scan import _PinProjection
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.tests.test_fr_monitor_run_pack import NOW, _run, env  # noqa: F401


def test_run_packed_across_pin_slice_boundary_defers_once_and_heals_next_pass(env, monkeypatch):  # noqa: F811
    root = Path(env.home.owner_home_dir)
    policy_path = Path(env.home.owner_retention_json)
    policy = json.loads(policy_path.read_text())
    policy["completed_task_days"] = 30
    policy_path.write_text(json.dumps(policy))

    expired_dir = root / "tasks" / "2025-10-01" / "expired_unreferenced_task"
    (expired_dir / "work" / "agents").mkdir(parents=True)
    old_ts = (NOW - timedelta(days=90)).timestamp()
    (expired_dir / "work" / "state.json").write_text(json.dumps({
        "version": 1,
        "task_id": "expired_unreferenced_task",
        "primary_run_id": "run_expired_unreferenced",
        "status": "DONE",
        "child_run_ids": [],
        "updated_at": old_ts,
    }))
    os.utime(expired_dir / "work" / "state.json", (old_ts, old_ts))

    settled_roots = [_run(env, idx)[1] for idx in range(4)]
    settled_states = {run / "work" / "state.json" for run in settled_roots}
    paused, real_read = [], _PinProjection._read

    # 走到暂停点要多少步随文件系统和建夹具的快慢变化（磁盘上曾是 110 个空目录，内存盘上没有一个数目能停在这里），
    # 所以不靠数目凑：读到第一个已结算运行的 state.json 中途，把这一片的预算用完。
    def read_and_pause_once(self, path):
        steps = real_read(self, path)
        if not paused and Path(path) in settled_states:
            paused.append(path)
            step = next(steps)
            self.budget.charge(entries=self.budget.max_entries)
            yield step
        return (yield from steps)

    monkeypatch.setattr(_PinProjection, "_read", read_and_pause_once)

    cfg = SimpleNamespace(retention_scan_slice_ms=60_000)
    # CI 在 23 点起跑时，原先向后约 26 小时跨过两天，页首日跳过运行；两小时已过一小时结算宽限。
    pass1_start = time.time() + timedelta(hours=2).total_seconds()
    pass1_results = []
    for step in range(32):
        res = owner_maintenance.run_owner_retention_if_due(
            env.home, now=pass1_start + step * 5, config=cfg,
        )
        if not res.ran:
            break
        pass1_results.append(res)

    assert len(paused) == 1, "the slice must have been paused inside the read of a settled run"
    marker1 = json.loads((root / "data" / "maintenance.json").read_text())
    assert not any(r.exists() for r in settled_roots), "all 4 settled runs should be packed"
    assert pass1_results[0].status == "success"
    assert any(r.status == "policy_unavailable" for r in pass1_results[1:])
    assert [e.get("error_code") for e in marker1.get("load_errors") or ()] == [
        "MEMORY_RETENTION_PIN_SOURCE_UNREADABLE"
    ]
    assert (marker1.get("storage_maintenance") or {}).get("deferred_reason") == "retention_not_safe"
    assert marker1.get("retention_scan_partial") is False
    assert marker1.get("maintenance_partial") is False
    assert expired_dir.exists(), "fail-closed deferral on Pass 1 must not delete anything"

    # Next due daily pass: heals with a fresh pin projection and reclaims the expired task.
    pass2_start = pass1_start + 86_700
    pass2_results = []
    for step in range(32):
        res = owner_maintenance.run_owner_retention_if_due(
            env.home, now=pass2_start + step * 5, config=cfg,
        )
        if not res.ran:
            break
        pass2_results.append(res)

    marker2 = json.loads((root / "data" / "maintenance.json").read_text())
    assert pass2_results and all(r.status == "success" for r in pass2_results), {
        "statuses": [r.status for r in pass2_results],
        "load_errors": marker2.get("load_errors"),
    }
    assert not marker2.get("load_errors")
    assert (marker2.get("storage_maintenance") or {}).get("deferred_reason") is None
    assert marker2.get("retention_scan_partial") is False
    assert marker2.get("maintenance_partial") is False
    assert not expired_dir.exists(), "Pass 2 should heal and delete expired_unreferenced_task"
