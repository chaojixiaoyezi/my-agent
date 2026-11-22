"""运行旧项目覆盖、真实创建、直接写入和跨库提交中断的生产入口。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.service import (
    mutate_existing_subagent_metadata,
)


def _agent(tmp_path, name="new", *, cap=2, **overrides):
    workspace = tmp_path / name
    workspace.mkdir(exist_ok=True)
    config = AgentConfig(
        model_backend="echo", my_agent_home=str(tmp_path / "home"), max_subagents=20,
        access_mode="full-access", **overrides,
    )
    agent = SimpleAgent(config, workspace)
    agent.owner_policy = replace(agent.owner_policy, max_subagents=cap)
    return agent


def _legacy_projects(tmp_path):
    return tmp_path / "home" / "owners" / "local" / "main" / "workspace" / "runtime" / "workspaces"


def _write_flat_legacy_run(project: Path, run_id: str, status: str):
    file = project / "subagents" / run_id / "task.json"
    file.parent.mkdir(parents=True)
    run = SubAgentTask(id=run_id, goal="legacy", thought="", plan=[], status=status,
                      root_id="legacy-root", parent_id="legacy-root")
    file.write_text(json.dumps(asdict(run)), encoding="utf-8")
    return file


def _wait_for_maintenance(manager):
    deadline = time.monotonic() + 30
    active = oc.owner_capacity_dir(manager)
    for _ in range(3000):
        with oc._MIGRATION_LOCK:
            idle = active not in oc._MIGRATION_ACTIVE
        if idle:
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    pytest.fail("owner capacity worker did not finish")


def _create(agent, goal):
    return CreateSubagentsTool(agent).execute({"items": [{"goal": goal}], "defer_start": True})


def test_real_create_after_mixed_legacy_migration_and_direct_terminal_write(tmp_path):
    projects = _legacy_projects(tmp_path)
    legacy = _write_flat_legacy_run(projects / "legacy-live", "legacy-run", "RUNNING")
    _write_flat_legacy_run(projects / "legacy-closed", "closed-run", "DONE")
    sidecars = projects / "lock-only" / "subagents"
    sidecars.mkdir(parents=True)
    (sidecars / ".create-subagents.guard.lock").touch()

    agent = _agent(tmp_path)
    manager = agent.subagents
    _wait_for_maintenance(manager)
    assert oc.owner_active_count(manager) == 1
    assert legacy.is_file()
    assert (sidecars / ".run-index.sqlite3").is_file()
    first = _create(agent, "当前项目第一条任务")
    assert first.ok, first.output
    assert oc.owner_active_count(manager) == 2
    refused = _create(agent, "真实满额后的任务")
    assert refused.error_code == "SUBAGENT_CAPACITY_EXCEEDED"
    assert refused.effect_outcome == "not_started"
    (child,) = manager.list_runs()
    mutate_existing_subagent_metadata(manager.workspace, child.id, lambda run: setattr(run, "status", "DONE"))
    assert oc.owner_active_count(manager) == 1
    assert _create(agent, "释放名额后补位").ok


def test_invalid_legacy_inventory_stays_unknown(tmp_path):
    projects = _legacy_projects(tmp_path)
    invalid = _write_flat_legacy_run(projects / "legacy-invalid", "legacy-run", "RUNNING")
    invalid.write_text("{", encoding="utf-8")

    agent = _agent(tmp_path)
    _wait_for_maintenance(agent.subagents)
    refused = _create(agent, "旧数据还没有核实")
    assert refused.error_code == "SUBAGENT_CAPACITY_UNAVAILABLE"
    assert refused.effect_outcome == "not_started"
    assert agent.subagents.list_runs() == []


def test_hard_exit_after_local_commit_before_owner_settlement(tmp_path):
    agent = _agent(tmp_path, cap=1, subagent_workspace="custom-subagents")
    manager = agent.subagents
    _wait_for_maintenance(manager)
    assert _create(agent, "中断后要核对的任务").ok
    (child,) = manager.list_runs()
    flags = ["-X", "gil=0"] if os.getenv("PYTHON_GIL") == "0" else []
    script = """
import os
import sys
from pathlib import Path
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.service import mutate_existing_subagent_metadata

original = oc.settle_capacity_changes
def crash_after_local_commit(intent):
    if next(iter(intent[-1].values())) == (0,):
        os._exit(73)
    original(intent)
oc.settle_capacity_changes = crash_after_local_commit
mutate_existing_subagent_metadata(Path(sys.argv[1]), sys.argv[2], lambda run: setattr(run, "status", "DONE"))
"""
    crash = subprocess.run([sys.executable, *flags, "-c", script, str(manager.workspace), child.id],
                           capture_output=True, text=True, timeout=60, check=False)
    assert crash.returncode == 73, crash.stderr
    assert manager.load(child.id).status == "DONE"
    assert oc.owner_active_count(manager) == 1, "未完成交接前保持保守占用"
    oc.maintain_owner_capacity(manager)
    _wait_for_maintenance(manager)
    assert oc.owner_active_count(manager) == 0
    assert _create(agent, "恢复确认终态后再派工").ok


def test_capacity_snapshot_and_cas_keep_cold_project_index_closed(tmp_path, monkeypatch):
    projects = _legacy_projects(tmp_path)
    _write_flat_legacy_run(projects / "legacy-live", "old-run", "RUNNING")
    agent = _agent(tmp_path)
    manager = agent.subagents
    _wait_for_maintenance(manager)

    original_scan = os.scandir
    original_open = oc.SubagentRunIndex._open_verified

    def guarded_scan(path):
        assert path != projects, "热容量读不能再次枚举项目目录"
        return original_scan(path)

    def guarded_open(index):
        assert index.workspace != projects / "legacy-live" / "subagents", "热容量读不能开旧项目索引"
        return original_open(index)

    monkeypatch.setattr(os, "scandir", guarded_scan)
    monkeypatch.setattr(oc.SubagentRunIndex, "_open_verified", guarded_open)
    assert oc.owner_active_count(manager) == 1
    decision = oc.reserve_owner_batch(manager, count=1, run_ids=["fresh-id"], caps={"owner": 2})
    assert decision.admitted and decision.owner_active == 1
    assert oc.release_owner_reservation(decision.reservation)


def test_hard_exit_before_local_commit_keeps_unpublished_reservation(tmp_path):
    agent = _agent(tmp_path, cap=1)
    manager = agent.subagents
    _wait_for_maintenance(manager)
    caps = {"owner": 1}
    decision = oc.reserve_owner_batch(manager, count=1, run_ids=["exit-first"], caps=caps, now=1000)
    assert decision.admitted
    flags = ["-X", "gil=0"] if os.getenv("PYTHON_GIL") == "0" else []
    script = """
import os
import sys
from pathlib import Path
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

original = oc.stage_capacity_changes
def crash_before_local_commit(*args):
    original(*args)
    os._exit(74)
oc.stage_capacity_changes = crash_before_local_commit
SubagentRunIndex(Path(sys.argv[1])).mark_pending("exit-first")
"""
    crash = subprocess.run([sys.executable, *flags, "-c", script, str(manager.workspace)],
                           capture_output=True, text=True, timeout=60, check=False)
    assert crash.returncode == 74, crash.stderr
    assert manager.persistence.run_index.pending_record("exit-first") is None
    assert oc.owner_active_count(manager) == 1
    assert not oc.release_owner_reservation(decision.reservation)
    oc.maintain_owner_capacity(manager)
    _wait_for_maintenance(manager)
    assert oc.owner_active_count(manager) == 1, "回滚投影不能释放尚未核实的预留"
    reclaimed = oc.reserve_owner_batch(
        manager, count=1, run_ids=["replacement"], caps=caps, now=decision.reservation.expires_at + 1,
    )
    assert reclaimed.admitted and reclaimed.reclaimed == 1
    assert oc.release_owner_reservation(reclaimed.reservation)


@pytest.mark.skipif(os.name == "nt", reason="此验证原地移走已打开的 SQLite 文件需要 POSIX rename")
def test_rebuild_missing_project_index_keeps_legacy_active_slot(tmp_path):
    projects = _legacy_projects(tmp_path)
    locator = _write_flat_legacy_run(projects / "legacy-live", "old-live", "RUNNING")
    agent = _agent(tmp_path)
    manager = agent.subagents
    _wait_for_maintenance(manager)
    assert oc.owner_active_count(manager) == 1

    index = locator.parent.parent / ".run-index.sqlite3"
    original = index.stat().st_ino
    backup = tmp_path / "retired-index"
    backup.mkdir()
    for file in index.parent.glob(index.name + "*"):
        file.rename(backup / file.name)

    assert oc.owner_active_count(manager) == 1, "项目索引缺失期间保留上一代的活跃占用"
    oc.maintain_owner_capacity(manager)
    _wait_for_maintenance(manager)
    assert index.stat().st_ino != original
    assert oc.owner_active_count(manager) == 1
    assert _create(agent, "已重建旧索引且仍有名额").ok
    assert _create(agent, "重建不能漏计原运行").error_code == "SUBAGENT_CAPACITY_EXCEEDED"


def test_deferred_index_batch_also_updates_owner_capacity(tmp_path):
    manager = _agent(tmp_path).subagents
    index = manager.persistence.run_index
    task = SubAgentTask(id="deferred", goal="deferred", thought="", plan=[], status="RUNNING")
    with index.connect() as connection:
        index.upsert(task, connection=connection)
    assert oc.owner_active_count(manager) == 1
    with index.connect() as connection:
        index.upsert(replace(task, status="DONE"), connection=connection)
    assert oc.owner_active_count(manager) == 0
