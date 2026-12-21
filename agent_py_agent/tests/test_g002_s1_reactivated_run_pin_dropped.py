"""Regression test for a packed run that is reactivated while a retention pin scan is mid-round.

Scenario (default configuration, real owner maintenance ticks and real workspace reactivation):
1. Tick 1: the retention pin projection lists runs/<day> (recording runs/<day> in snapshot.sources
   and r0000 in ("dir", runs/<day>).extra), then pauses inside tasks/ on the 128-entry slice budget
   (retention_scan_partial=True). On the same tick, the run page packs settled r0000 and registers
   the move via record_moved_run_directory (snapshot.removed_roots + directory_removals[runs/<day>]).
2. Between tick 1 and tick 2: r0000 is reactivated with an active running claim through
   ensure_run_workspace -> restore_packed_run, putting runs/<day>/r0000 back as RUNNING while its
   work/state.json references an aged completed task in evidence_refs.
3. Remaining Day 1 slices + Day 2 maintenance: forgetting runs/<day> on directory-generation
   mismatch must also clear its child entries from removed_roots so ("dir", runs/<day>).extra is
   not pruned after re-listing and the active RUNNING run keeps pinning its referenced task.
"""
from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    FinishRunWorkspaceRequest,
    ensure_run_workspace,
    finish_run_workspace,
)
from agent_py_agent.tests.test_fr_monitor_run_pack import NOW, env  # noqa: F401
from agent_py_agent.tests.test_fr_run_pack_with_retention_scan import maintenance_day


def _settled_packable_run(o):
    task = f"srun_{0:032x}"
    with o.store.tasks.transition_guard(task):
        assert o.store.tasks.bind({
            "thread_id": o.thread, "task_id": task, "goal": "Count blue tiles", "now": 1000.0,
        }).status == "active"
    claim = o.store.claims.acquire({
        "thread_id": o.thread, "task_id": task, "reason": "scheduled_job_due", "now": 1000.0,
    })
    paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=Path(o.home.owner_home_dir), template="runs/{date}/r0000",
        task_name="count-blue-tiles", user_prompt="Count blue tiles",
        request_id=task, run_id=task, task_id=task,
        owner_id=o.home.owner_id, owner_home=str(o.home.owner_home_dir),
        source="background_main_agent", task_link_store="conversations",
    ))
    assert finish_run_workspace(FinishRunWorkspaceRequest(
        root=paths.root, request_id=task, run_id=task, task_id=task, status="DONE",
    )) is not None
    with o.store.tasks.transition_guard(task):
        assert o.store.tasks.update_status({
            "task_id": task, "status": "completed", "now": 1001.0,
        }).status == "completed"
    assert o.store.claims.finish({
        "thread_id": o.thread, "claim_id": claim["claim_id"], "status": "finished", "now": 1001.0,
    })["status"] == "finished"
    return task, paths.root


def test_reactivated_packed_run_keeps_pin_protection_for_referenced_task(env):  # noqa: F811
    root = Path(env.home.owner_home_dir)
    policy_path = Path(env.home.owner_retention_json)
    policy = json.loads(policy_path.read_text())
    policy["completed_task_days"] = 30
    policy_path.write_text(json.dumps(policy))

    referenced_task_id = "task_pinned_by_reactivated_run"
    referenced_dir = root / "tasks" / "2025-10-01" / "referenced_old_task"
    (referenced_dir / "work" / "agents").mkdir(parents=True)
    old_ts = (NOW - timedelta(days=90)).timestamp()
    (referenced_dir / "work" / "state.json").write_text(json.dumps({
        "version": 1,
        "task_id": referenced_task_id,
        "primary_run_id": "run_old_referenced",
        "status": "DONE",
        "child_run_ids": [],
        "updated_at": old_ts,
    }))
    os.utime(referenced_dir / "work" / "state.json", (old_ts, old_ts))

    # Keep r0000 as the sole run in runs/<day> so the bounded run page packs it on tick 1 without
    # spending its 25 ms slice budget retiring unmarked run locks first; 120 empty task directories
    # make the default 128-entry pin slice pause in tasks/ after listing runs/<day>.
    task0, run0_root = _settled_packable_run(env)
    for idx in range(120):
        (root / "tasks" / "2026-12-01" / f"empty_task_{idx:04d}").mkdir(parents=True)

    day1 = maintenance_day(run0_root)

    first = owner_maintenance.run_owner_retention_if_due(env.home, now=day1)
    marker1 = json.loads((root / "data" / "maintenance.json").read_text())
    assert first.ran and marker1.get("retention_scan_partial") is True
    assert not run0_root.exists(), "r0000 should be packed on tick 1"

    day_key = run0_root.parent.name
    claim = env.store.claims.acquire({
        "thread_id": env.thread, "task_id": task0, "reason": "resume", "now": day1,
    })
    assert claim and claim["status"] == "running"
    restored = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=root, template=f"runs/{{date}}/{run0_root.name}",
        task_name="count-blue-tiles", user_prompt="Count blue tiles",
        request_id=task0 + "_resumed", run_id=task0 + "_resumed", task_id=task0,
        owner_id=env.home.owner_id, owner_home=str(root),
        source="background_main_agent", created_at=f"{day_key}T12:00:00+00:00",
        task_link_store="conversations",
    ))
    assert restored.root == run0_root and run0_root.exists()
    state_file = run0_root / "work" / "state.json"
    state_payload = json.loads(state_file.read_text())
    assert state_payload["status"] == "RUNNING"
    state_payload["evidence_refs"] = [referenced_task_id]
    state_file.write_text(json.dumps(state_payload))

    for step in range(1, 32):
        if not owner_maintenance.run_owner_retention_if_due(env.home, now=day1 + step * 5).ran:
            break
    day2 = day1 + 86_700
    for step in range(32):
        if not owner_maintenance.run_owner_retention_if_due(env.home, now=day2 + step * 5).ran:
            break

    assert run0_root.exists() and json.loads(state_file.read_text())["status"] == "RUNNING"
    assert referenced_dir.exists(), (
        f"Active RUNNING run {run0_root} still references {referenced_task_id} in evidence_refs, "
        f"but retention deleted {referenced_dir}!"
    )
