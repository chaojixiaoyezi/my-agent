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
    assert oc.SubagentRunIndex(sidecars, read_only=True).readiness()["complete"]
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

    agent = _agent(tmp_path, cap=1)
    _wait_for_maintenance(agent.subagents)
    projection = oc._CapacityIndex(oc.owner_capacity_dir(agent.subagents))
    legacy = oc.SubagentRunIndex(invalid.parent.parent)
    oc._seed_project_capacity(projection, legacy)
    with legacy.committed() as db:
        assert tuple(db.execute("SELECT done,error_type FROM run_inventory WHERE run_id='legacy-run'").fetchone()) == (0, "JSONDecodeError")
    with projection.committed() as db:
        assert tuple(db.execute("SELECT complete FROM cap_projects WHERE path=?", (str(legacy.workspace),)).fetchone()) == (0,)

    refused = _create(agent, "未知旧数据按一槽计算")
    assert refused.error_code == "SUBAGENT_CAPACITY_EXCEEDED"
    assert refused.effect_outcome == "not_started"
    assert agent.subagents.list_runs() == []
    agent.owner_policy = replace(agent.owner_policy, max_subagents=2)
    admitted = _create(agent, "保守上界内仍可创建")
    assert admitted.ok, admitted.output
    assert oc.owner_active_count(agent.subagents) == 2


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

    legacy_idx = oc.SubagentRunIndex(locator.parent.parent)
    original = legacy_idx.index_generation_id()
    from agent_py_agent.agent.subagents.services.persistence.run_index import _RUN_ENABLED_FAMILIES

    with legacy_idx.connect() as db:
        rk = legacy_idx.root_key
        for tbl in ("run_runs", "run_meta", "run_inventory", "run_skill_reference_fingerprints"):
            db.execute(f"DELETE FROM {tbl} WHERE root_key=?", (rk,))
        db.execute("DELETE FROM kept_families WHERE family=?", (legacy_idx._family_name,))
    _RUN_ENABLED_FAMILIES.discard((str(legacy_idx._owner_root), legacy_idx._family_name))

    assert oc.owner_active_count(manager) == 1, "项目索引缺失期间保留上一代的活跃占用"
    oc.maintain_owner_capacity(manager)
    _wait_for_maintenance(manager)
    assert oc.SubagentRunIndex(locator.parent.parent, read_only=True).index_generation_id() != original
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


def _populated_project_inventory(tmp_path, *, total):
    projects = _legacy_projects(tmp_path)
    legacy_paths = []
    for number in range(total):
        project = projects / f"old-{number:03d}"
        project.mkdir(parents=True)
        if number < 10:
            _write_flat_legacy_run(project, f"run-{number}", "RUNNING" if number < 3 else "DONE")
        elif number < 29:
            subagents = project / "subagents"
            subagents.mkdir()
            (subagents / "existing.lock").touch()
        if number < 29:
            legacy_paths.append(project / "subagents")
    return projects.parent / "services" / "subagent_capacity", legacy_paths


@pytest.mark.skipif(not oc.native_directory_cursor_supported(), reason="验证原生目录续点的跨进程持久化")
def test_native_210_project_discovery_resumes_from_a_durable_page(tmp_path, monkeypatch):
    directory, indexes = _populated_project_inventory(tmp_path, total=210)
    flags = ["-X", "gil=0"] if os.getenv("PYTHON_GIL") == "0" else []
    script = """
import json
import os
import sys
from pathlib import Path
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc

projection = oc._CapacityIndex(Path(sys.argv[1]))
assert oc._advance_native_discovery(projection) == (False, True)
with projection.committed() as db:
    print(json.dumps(oc._discovery_state(db)), flush=True)
os._exit(75)
"""
    crashed = subprocess.run([sys.executable, *flags, "-c", script, str(directory)],
                             capture_output=True, text=True, timeout=60, check=False)
    assert crashed.returncode == 75, crashed.stderr
    complete, generation, durable_cursor = json.loads(crashed.stdout)
    assert complete == 0 and generation and json.loads(durable_cursor)["offset"] > 0
    original = oc.directory_page
    used_cursors = []

    def observe_checkpoint(source, cookie, **limits):
        used_cursors.append(cookie)
        return original(source, cookie, **limits)

    monkeypatch.setattr(oc, "directory_page", observe_checkpoint)
    for _ in range(24):
        if not oc._run_owner_capacity_maintenance(directory):
            break
    assert used_cursors[0] == durable_cursor
    assert all(oc.SubagentRunIndex(sub_dir, read_only=True).readiness()["complete"] for sub_dir in indexes)
    agent = _agent(tmp_path, cap=4)
    _wait_for_maintenance(agent.subagents)
    assert oc.owner_active_count(agent.subagents) == 3
    assert _create(agent, "跨进程续扫之后占用唯一剩余席位").ok
    assert _create(agent, "超出迁移后的容量").error_code == "SUBAGENT_CAPACITY_EXCEEDED"


@pytest.mark.skipif(not oc.native_directory_cursor_supported(), reason="原生目录代次与旧续点")
def test_changed_project_directory_restarts_old_cookie(tmp_path, monkeypatch):
    directory, _ = _populated_project_inventory(tmp_path, total=132)
    projection = oc._CapacityIndex(directory)
    assert oc._advance_native_discovery(projection) == (False, True)
    previous_generation = oc._inventory_generation(_legacy_projects(tmp_path))
    _write_flat_legacy_run(_legacy_projects(tmp_path) / "new-external", "new-run", "RUNNING")
    assert oc._inventory_generation(_legacy_projects(tmp_path)) != previous_generation

    original = oc.directory_page
    starts = []

    def observe_reset(source, cookie, **limits):
        starts.append(cookie)
        return original(source, cookie, **limits)

    monkeypatch.setattr(oc, "directory_page", observe_reset)
    assert oc._advance_native_discovery(projection) == (False, True)
    assert starts == [""]
    for _ in range(24):
        if not oc._run_owner_capacity_maintenance(directory):
            break
    agent = _agent(tmp_path, cap=5)
    _wait_for_maintenance(agent.subagents)
    assert oc.owner_active_count(agent.subagents) == 4


def test_portable_directory_inventory_uses_bounded_pages(tmp_path, monkeypatch):
    directory, indexes = _populated_project_inventory(tmp_path, total=132)
    monkeypatch.setattr(oc, "native_directory_cursor_supported", lambda: False)
    published_sizes = []
    publish = oc._publish_discovery_page

    def record_page(projection, source, previous, generation, cursor, names, finished):
        published_sizes.append(len(names))
        return publish(projection, source, previous, generation, cursor, names, finished)

    monkeypatch.setattr(oc, "_publish_discovery_page", record_page)
    assert not oc._run_owner_capacity_maintenance(directory)
    assert len(published_sizes) >= 3 and sum(published_sizes) == 132
    assert max(published_sizes) <= oc._MIGRATION_PAGE
    assert all(oc.SubagentRunIndex(sub_dir, read_only=True).readiness()["complete"] for sub_dir in indexes)
    agent = _agent(tmp_path, cap=4)
    _wait_for_maintenance(agent.subagents)
    assert oc.owner_active_count(agent.subagents) == 3


def test_owner_snapshot_retries_a_transient_sidecar_readback(tmp_path, monkeypatch):
    manager = _agent(tmp_path, cap=1).subagents
    _wait_for_maintenance(manager)
    caps = {"owner": 1}
    reserved = oc.reserve_owner_batch(manager, count=1, run_ids=["only-slot"], caps=caps).reservation
    assert reserved is not None
    original = oc._CapacityIndex.committed
    checks = []

    from contextlib import contextmanager

    @contextmanager
    def invalidate_first_completed_snapshot(index):
        if isinstance(index, oc._CapacityIndex) and index.read_only:
            checks.append(index.path)
            if len(checks) == 1:
                with original(index) as db:
                    yield db
                    raise oc.SubagentRunIndexUnavailable("controlled SQLite sidecar rollover on readback")
                return
        with original(index) as db:
            yield db

    monkeypatch.setattr(oc._CapacityIndex, "committed", invalidate_first_completed_snapshot)
    assert oc.owner_active_count(manager) == 1
    assert len(checks) == 2 and checks[0] == checks[1]
    assert oc.release_owner_reservation(reserved)
