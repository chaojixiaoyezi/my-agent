"""Owner 库存上界、写入交接和跨进程预留使用原 SQLite 及账本。"""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc


def _indexes(tmp_path):
    runtime = tmp_path / "workspace" / "runtime"
    directory = runtime / "services" / "subagent_capacity"
    good = runtime / "workspaces" / "healthy" / "subagents"
    historical = runtime / "workspaces" / "historical" / "subagents"
    good.mkdir(parents=True)
    historical.mkdir(parents=True)
    own = oc.SubagentRunIndex(good)
    legacy = oc.SubagentRunIndex(historical)
    aggregate = oc._CapacityIndex(directory)
    assert oc._portable_discovery(aggregate)
    oc._seed_project_capacity(aggregate, own)
    manager = SimpleNamespace(
        workspace=good, persistence=SimpleNamespace(run_index=own, open_subagent_stores=lambda: None),
        home_paths=SimpleNamespace(owner_workspace_dir=runtime.parent),
    )
    return manager, aggregate, legacy


def _reserve(manager, *, cap, run_id="fresh-id"):
    return oc.reserve_owner_batch(manager, count=1, run_ids=[run_id], caps={"owner": cap})


def test_t8_missing_inventory_does_not_hold_capacity_and_mismatch_uses_one_slot(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        db.executemany(
            "INSERT INTO inventory(run_id,done,error_type) VALUES(?,1,?)",
            (("missing", "FileNotFoundError"), ("not-directory", "NotADirectoryError"),
             ("permanent-path", "NoFollowPathError"), ("mismatch", "InventoryCanonicalMismatch")),
        )

    assert not oc._maintenance_pass(aggregate, "")[1]
    with aggregate.committed() as db:
        assert db.execute("SELECT complete FROM projects WHERE path=?", (str(legacy.workspace),)).fetchone() == (1,)
        assert oc._require_owner_coverage(db) == 1
    with legacy.committed() as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone() == (0,)

    decision = _reserve(manager, cap=1)
    assert not decision.admitted and decision.owner_active == 1
    decision = _reserve(manager, cap=2)
    assert decision.admitted and decision.owner_active == 1
    assert oc.release_owner_reservation(decision.reservation, manager=manager)


def test_t9_partial_inventory_holds_unprojected_active_plus_unknown(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key IN ('complete','inventory_ready')")
        db.execute("INSERT INTO inventory(run_id,done,error_type) VALUES('unknown',0,'PermissionError')")
        db.execute("INSERT INTO runs(run_id,active,updated) VALUES('unprojected-active',1,0)")
    oc._seed_project_capacity(aggregate, legacy)
    with pytest.raises(oc.OwnerCapacityUnavailable, match="未取得容量上界"):
        _reserve(manager, cap=99)

    with legacy.connect(write=True) as db:
        db.execute("UPDATE meta SET value=1 WHERE key='inventory_ready'")
    oc._seed_project_capacity(aggregate, legacy)
    with aggregate.committed() as db:
        assert db.execute("SELECT complete FROM projects WHERE path=?", (str(legacy.workspace),)).fetchone() == (0,)
    assert not _reserve(manager, cap=2).admitted
    decision = _reserve(manager, cap=3)
    assert decision.admitted and decision.owner_active == 2
    assert oc.release_owner_reservation(decision.reservation, manager=manager)

    # 普通写者跨库提交新责任，可见时必须已占用，不等待下一次库存分页。
    legacy.mark_pending("newly-active")
    assert oc.owner_active_count(manager) == 3
    assert not _reserve(manager, cap=3).admitted

@pytest.mark.skipif(os.name == "nt", reason="需要 POSIX 移走已打开的 SQLite 文件")
def test_nonrequest_index_replacement_invalidates_bound_on_generation_sweep(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
        db.execute("INSERT INTO inventory(run_id,done,error_type) VALUES('unknown',0,'PermissionError')")
    oc._seed_project_capacity(aggregate, legacy)

    os.replace(legacy.path, Path(str(legacy.path) + ".old"))
    legacy.path.touch()
    assert oc.owner_active_count(manager) == 1, "非请求项目沿原有代次巡检，不热开项目库"
    oc._verify_project_generations(aggregate)
    with pytest.raises(oc.OwnerCapacityUnavailable, match="未取得容量上界"):
        _reserve(manager, cap=99)


def test_unsealed_same_generation_discards_old_bound_when_observed(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
        db.execute("INSERT INTO inventory(run_id,done,error_type) VALUES('unknown',0,'PermissionError')")
    oc._seed_project_capacity(aggregate, legacy)
    assert oc.owner_active_count(manager) == 1
    with legacy.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='inventory_ready'")
    oc._seed_project_capacity(aggregate, legacy)
    with pytest.raises(oc.OwnerCapacityUnavailable, match="未取得容量上界"):
        _reserve(manager, cap=99)


def test_t9_unrecognized_done_error_cannot_prove_capacity(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        db.execute("INSERT INTO inventory(run_id,done,error_type) VALUES('unknown',1,'PermissionError')")
    oc._seed_project_capacity(aggregate, legacy)
    with pytest.raises(oc.OwnerCapacityUnavailable, match="未取得容量上界"):
        _reserve(manager, cap=99)


def test_partial_upper_bound_counts_pending_crash_before_local_commit(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
        db.execute("INSERT INTO inventory(run_id,done,error_type) VALUES('unknown',0,'PermissionError')")
    oc._seed_project_capacity(aggregate, legacy)
    script = """
import os
import sys
from pathlib import Path
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc

project = oc.SubagentRunIndex(Path(sys.argv[1]))
original = oc.stage_capacity_changes
def stage_then_exit(*args):
    original(*args)
    os._exit(73)
oc.stage_capacity_changes = stage_then_exit
project.mark_pending('newly-active')
"""
    flags = ["-X", "gil=0"] if os.getenv("PYTHON_GIL") == "0" else []
    crashed = subprocess.run([sys.executable, *flags, "-c", script, str(legacy.workspace)],
                             capture_output=True, timeout=30, check=False)
    assert crashed.returncode == 73, crashed.stderr.decode()
    with legacy.committed() as db:
        assert db.execute("SELECT 1 FROM runs WHERE run_id='newly-active'").fetchone() is None
    assert oc.owner_active_count(manager) == 2
    assert not _reserve(manager, cap=2).admitted
    oc._seed_project_capacity(aggregate, legacy)
    assert oc.owner_active_count(manager) == 1
    decision = _reserve(manager, cap=2)
    assert decision.admitted
    assert oc.release_owner_reservation(decision.reservation, manager=manager)


def test_one_pass_skips_4097_known_missing_and_1531_inactive_rows(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        # 模拟升级前的索引。存量索引只由维护写者安装。
        db.execute("DROP INDEX inventory_capacity_contributors")
        db.executemany("INSERT INTO inventory(run_id,done,error_type) VALUES(?,1,'FileNotFoundError')",
                       ((f"missing-{n:05d}",) for n in range(4097)))
        db.executemany("INSERT INTO runs(run_id,active,updated) VALUES(?,0,0)",
                       ((f"inactive-{n:05d}",) for n in range(1531)))
    assert oc._seed_project_capacity(aggregate, legacy)
    with legacy.committed() as db:
        assert not oc.has_capacity_inventory_index(db)
    with pytest.raises(oc.OwnerCapacityUnavailable, match="未取得容量上界"):
        _reserve(manager, cap=1)

    assert not oc._maintenance_pass(aggregate, "")[1]
    with aggregate.committed() as db:
        assert db.execute("SELECT complete,inventory_after FROM projects WHERE path=?",
                          (str(legacy.workspace),)).fetchone() == (1, -1)
        assert db.execute("SELECT count(*) FROM occupancy WHERE project=?", (str(legacy.workspace),)).fetchone() == (0,)
    assert _reserve(manager, cap=1).admitted

    # 已终结的历史不进入容量投影，原预留仍可按准确 ID 证明已发表。
    known, in_flight, _ = oc._read_reservation_settlement_evidence(
        aggregate.workspace, legacy, str(legacy.workspace), oc._index_generation(legacy),
        ["inactive-00000", "inactive-01530", "not-published"],
    )
    assert known == {"inactive-00000", "inactive-01530"}
    assert not in_flight


def test_inventory_resolution_during_paging_cannot_drop_unverified_slots(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
        db.executemany("INSERT INTO inventory(run_id,done,error_type) VALUES(?,0,'PermissionError')",
                       ((f"pending-{n:03d}",) for n in range(oc._MIGRATION_PAGE + 2)))
    assert oc._seed_project_capacity(aggregate, legacy)
    with legacy.connect(write=True) as db:
        db.execute("UPDATE inventory SET done=1,error_type='FileNotFoundError' WHERE seq=?",
                   (1,))
        db.execute("UPDATE inventory SET done=1,error_type='InventoryCanonicalMismatch' WHERE seq=?",
                   (oc._MIGRATION_PAGE + 1,))
    assert not oc._seed_project_capacity(aggregate, legacy)
    assert oc.owner_active_count(manager) == oc._MIGRATION_PAGE + 2
    assert not _reserve(manager, cap=oc._MIGRATION_PAGE + 2).admitted

    with legacy.connect(write=True) as db:
        db.execute("UPDATE inventory SET done=1,error_type='NotADirectoryError' WHERE done=0")
        db.execute("UPDATE meta SET value=1 WHERE key='complete'")
    assert not oc._seed_project_capacity(aggregate, legacy)
    assert oc.owner_active_count(manager) == 1
    assert _reserve(manager, cap=2).admitted


def test_generation_aggregate_exceeds_one_project_page(tmp_path, monkeypatch):
    manager, aggregate, legacy = _indexes(tmp_path)
    indexes = [legacy]
    for number in range(oc._MIGRATION_PAGE):
        workspace = legacy.workspace.parent.parent / f"partial-{number:03d}" / "subagents"
        workspace.mkdir(parents=True)
        indexes.append(oc.SubagentRunIndex(workspace))
    for index in indexes:
        with index.connect(write=True) as db:
            db.execute("UPDATE meta SET value=0 WHERE key='complete'")
            db.execute("INSERT INTO inventory(run_id,done,error_type) VALUES('unknown',0,'PermissionError')")
        assert not oc._seed_project_capacity(aggregate, index)

    original = oc._index_generation

    def required_generation_only(index):
        assert index.path.parent == manager.workspace
        return original(index)

    monkeypatch.setattr(oc, "_index_generation", required_generation_only)
    assert not _reserve(manager, cap=len(indexes)).admitted
    assert _reserve(manager, cap=len(indexes) + 1).admitted


def test_classified_missing_preserves_current_run_and_pending_occupancy(tmp_path):
    manager, aggregate, legacy = _indexes(tmp_path)
    with legacy.connect(write=True) as db:
        db.executemany("INSERT INTO inventory(run_id,done,error_type) VALUES(?,1,'FileNotFoundError')",
                       (("active",), ("pending-without-row",)))
        db.execute("INSERT INTO runs(run_id, active, updated) VALUES('active',1,0)")
        db.execute("INSERT INTO pending_commits VALUES('pending-without-row','{}',1)")
    assert not oc._seed_project_capacity(aggregate, legacy)
    assert oc.owner_active_count(manager) == 2
    assert not _reserve(manager, cap=2).admitted
    assert _reserve(manager, cap=3).admitted


def test_own_generation_registration_is_not_a_concurrent_prune(tmp_path, monkeypatch):
    _manager, aggregate, legacy = _indexes(tmp_path)
    project = str(legacy.workspace)
    with aggregate.committed() as db:
        assert db.execute("SELECT generation FROM projects WHERE path=?", (project,)).fetchone() == ("",), "发现只登记占位代次"
    assert not oc._seed_project_capacity(aggregate, legacy), "首轮种子登记真实代次的清理代次自增不是并发清理"
    with aggregate.committed() as db:
        assert db.execute("SELECT generation,complete FROM projects WHERE path=?",
                          (project,)).fetchone() == (oc._index_generation(legacy), 1)

    real_connect = aggregate.connect

    @contextmanager
    def connect_after_concurrent_prune(*, write=False):
        if write:  # 步骤 1 快照之后、步骤 3 写事务之前，另一写者清理墓碑并推进清理代次
            monkeypatch.setattr(aggregate, "connect", real_connect)
            with real_connect(write=True) as other:
                other.execute("UPDATE projects SET prune_epoch=prune_epoch+1 WHERE path=?", (project,))
        with real_connect(write=write) as db:
            yield db

    monkeypatch.setattr(aggregate, "connect", connect_after_concurrent_prune)
    assert oc._seed_project_capacity(aggregate, legacy), "真实并发清理仍使本轮快照作废并重试"
    assert not oc._seed_project_capacity(aggregate, legacy)


@pytest.mark.skipif(os.name == "nt", reason="需要 POSIX 移走已打开的 SQLite 文件")
def test_new_generation_staging_cannot_settle_previous_intent(tmp_path):
    from agent_py_agent.agent.subagents.models import SubAgentTask

    manager, aggregate, legacy = _indexes(tmp_path)
    legacy.mark_pending("same-id")
    predecessor = oc._index_generation(legacy)
    with aggregate.connect(write=True) as db:
        db.execute("UPDATE occupancy SET intent='old-owner-intent' WHERE project=? AND run_id='same-id'",
                   (str(legacy.workspace),))
    backup = tmp_path / "old-index"
    backup.mkdir()
    for file in legacy.workspace.glob(".run-index.sqlite3*"):
        file.rename(backup / file.name)

    current = oc.SubagentRunIndex(legacy.workspace)
    generation = oc._index_generation(current)
    assert generation != predecessor
    task = SubAgentTask(id="same-id", goal="", thought="", plan=[], status="DONE")
    current.upsert(task)
    oc._seed_project_capacity(aggregate, current)
    with aggregate.committed() as db:
        assert db.execute("SELECT active,generation,intent FROM occupancy WHERE project=? AND run_id='same-id'",
                          (str(current.workspace),)).fetchone() == (1, predecessor, "old-owner-intent")
        ledger = {"reservations": {"new": {"workspace": str(current.workspace), "count": 1, "run_ids": ["same-id"]}}}
        assert oc._owner_occupancy(db, ledger) == (1, 1)
    assert not _reserve(manager, cap=1).admitted
