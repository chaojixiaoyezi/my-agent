"""W2 P1-1 回归测试：跨重启 UUID 代次、旧代占用迁移与清理、消失目录退场、complete=0 解除死锁、队头阻塞消除与零 I/O 健康计数。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_unlocked
from agent_py_agent.agent.io.sqlite_pool import invalidate as invalidate_sqlite_pool
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home


@pytest.fixture(params=[
    pytest.param(OwnerIdentity.local_main(), id="local-main"),
    pytest.param(OwnerIdentity.provider_user("feishu", "ou_w2_parity"), id="feishu-scoped"),
])
def owner(tmp_path, request):
    home = ensure_owner_home(tmp_path / "host", request.param)
    try:
        yield home
    finally:
        oc.shutdown_owner_capacity_maintenance(home.root)


def _setup_project(owner, name: str, *, complete: bool = True):
    workspace = owner.workspace_dir / "runtime" / "workspaces" / name / "subagents"
    workspace.mkdir(parents=True, exist_ok=True)
    directory = oc.owner_capacity_dir(SimpleNamespace(owner_workspace_dir=owner.workspace_dir))
    index = SubagentRunIndex(workspace, capacity_directory=directory)
    index.prepare_inventory()
    projection = oc._capacity_index(directory)
    if complete:
        assert oc._portable_discovery(projection)
        assert not oc._seed_project_capacity(projection, index)
    else:
        with projection.connect(write=True) as db:
            oc._register_project(db, str(workspace), oc._index_generation(index))
    return SimpleNamespace(
        workspace=workspace,
        owner_workspace_dir=owner.workspace_dir,
        persistence=SimpleNamespace(run_index=index, open_subagent_stores=lambda: None),
    )


def _exited_pid_with_start_time():
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE,
    ) as proc:
        start_time = oc.process_start_time(proc.pid)
        proc.communicate(input=b"x", timeout=5)
        return proc.pid, start_time


def test_reboot_st_dev_shift_preserves_uuid_generation_and_basis(owner, monkeypatch):
    vanished = _setup_project(owner, "reboot-vanished")
    requester = _setup_project(owner, "reboot-requester")
    directory = oc.owner_capacity_dir(requester)
    projection = oc._capacity_index(directory)

    run_gen = vanished.persistence.run_index.index_generation_id()
    cap_gen = projection.capacity_generation_id()
    assert run_gen and run_gen.startswith("uuid:")
    assert cap_gen and cap_gen.startswith("cap:")

    dead_pid, dead_start = _exited_pid_with_start_time()
    decision = oc.reserve_owner_batch(vanished, count=2, run_ids=["r-1", "r-2"], caps={"owner": 10}, now=1000.0)
    assert decision is not None and decision.admitted
    ledger = oc._read_ledger(directory)
    res_row = ledger["reservations"][decision.reservation.reservation_id]
    assert res_row["publication_basis"] == cap_gen
    res_row["pid"] = dead_pid
    res_row["creator_start_time"] = dead_start
    with oc._owner_transaction(directory):
        write_private_json_file_atomic_unlocked(directory / oc._LEDGER_NAME, ledger)

    # 模拟 macOS 重启/APFS 挂载导致整卷 st_dev 变化但文件 inode 与 SQLite 内容完全不变，并清理进程内池与绑定缓存。
    for db_path in (
        vanished.persistence.run_index.path,
        requester.persistence.run_index.path,
        directory / oc._CapacityIndex.filename,
    ):
        invalidate_sqlite_pool(db_path)
    for idx_obj in (
        vanished.persistence.run_index,
        vanished.persistence.run_index._reader,
        requester.persistence.run_index,
        requester.persistence.run_index._reader,
    ):
        if hasattr(idx_obj, "_cached_generation"):
            delattr(idx_obj, "_cached_generation")

    real_os_lstat = os.lstat
    real_os_stat = os.stat
    real_os_fstat = os.fstat
    target_stats = [
        path.lstat()
        for pattern in (".run-index.sqlite3*", f"{oc._CapacityIndex.filename}*")
        for path in (
            *vanished.workspace.glob(pattern),
            *requester.workspace.glob(pattern),
            *directory.glob(pattern),
        )
    ] + [vanished.workspace.lstat(), requester.workspace.lstat(), directory.lstat()]
    target_inos = {info.st_ino for info in target_stats}
    orig_devs = {int(info.st_dev) for info in target_stats}

    def shifted_stat(result):
        if result.st_ino not in target_inos or int(result.st_dev) not in orig_devs:
            return result
        items = list(result)
        items[2] = int(items[2]) + 4096
        extra = {
            key: getattr(result, key)
            for key in ("st_atime_ns", "st_mtime_ns", "st_ctime_ns", "st_birthtime_ns", "st_flags", "st_gen", "st_birthtime")
            if hasattr(result, key)
        }
        return os.stat_result(items, extra)

    monkeypatch.setattr(os, "lstat", lambda p, *a, **kw: shifted_stat(real_os_lstat(p, *a, **kw)))
    monkeypatch.setattr(os, "stat", lambda p, *a, **kw: shifted_stat(real_os_stat(p, *a, **kw)))
    monkeypatch.setattr(os, "fstat", lambda fd: shifted_stat(real_os_fstat(fd)))
    with oc._INDEX_GENERATION_LOCK:
        oc._INDEX_GENERATION_CACHE.clear()
    with oc._CAPACITY_INDEX_LOCK:
        oc._CAPACITY_INDEXES.clear()

    assert oc._index_generation(SimpleNamespace(path=vanished.persistence.run_index.path)) == run_gen
    assert oc._index_generation(SimpleNamespace(path=requester.persistence.run_index.path)) == oc._index_generation(
        requester.persistence.run_index,
    )
    oc._verify_project_generations(oc._capacity_index(directory))
    with oc._capacity_index(directory, read_only=True).committed() as db:
        assert db.execute("SELECT complete FROM projects WHERE path=?", (str(requester.workspace),)).fetchone() == (1,)
        assert db.execute("SELECT complete FROM projects WHERE path=?", (str(vanished.workspace),)).fetchone() == (1,)

    # 模拟重启后目录消失且预约过期：UUID publication_basis 仍能通过核验并回收。
    shutil.rmtree(vanished.workspace)
    follow = oc.reserve_owner_batch(requester, count=1, run_ids=["r-next"], caps={"owner": 10}, now=1400.0)
    assert follow is not None and follow.admitted and follow.reclaimed == 2
    assert oc.release_owner_reservation(follow.reservation, manager=requester)


def test_legacy_dev_ino_generation_migrates_in_place_without_reset(owner, tmp_path):
    project = _setup_project(owner, "legacy-upgrade")
    directory = oc.owner_capacity_dir(project)
    projection = oc._capacity_index(directory)
    project.persistence.run_index.upsert(SubAgentTask(id="live-1", goal="keep", thought="", plan=[], status="RUNNING"))

    with project.persistence.run_index.connect(write=True) as db:
        db.execute("DELETE FROM meta WHERE key='index_generation_id'")
    # 清理本地缓存并回退为旧 dev:ino 代次。
    if hasattr(project.persistence.run_index, "_cached_generation"):
        delattr(project.persistence.run_index, "_cached_generation")
    if hasattr(project.persistence.run_index._reader, "_cached_generation"):
        delattr(project.persistence.run_index._reader, "_cached_generation")
    with oc._INDEX_GENERATION_LOCK:
        oc._INDEX_GENERATION_CACHE.clear()

    stat_info = project.persistence.run_index.path.lstat()
    legacy_gen = f"{stat_info.st_dev}:{stat_info.st_ino}"
    with projection.connect(write=True) as db:
        db.execute("UPDATE projects SET generation=?, prune_epoch=3 WHERE path=?", (legacy_gen, str(project.workspace)))
        db.execute("UPDATE occupancy SET generation=? WHERE project=?", (legacy_gen, str(project.workspace)))

    before_migrations = oc.owner_capacity_health_snapshot()["generation_migrations"]
    # 模拟重启后以可写方式打开索引，自动写入 index_generation_id UUID 并原地迁移。
    reopened = SubagentRunIndex(project.workspace, capacity_directory=directory)
    new_uuid = reopened.index_generation_id()
    assert new_uuid and new_uuid.startswith("uuid:")
    oc._verify_project_generations(projection)

    with projection.committed() as db:
        proj_row = db.execute(
            "SELECT generation, complete, prune_epoch FROM projects WHERE path=?",
            (str(project.workspace),),
        ).fetchone()
        occ_row = db.execute(
            "SELECT generation, active FROM occupancy WHERE project=? AND run_id='live-1'",
            (str(project.workspace),),
        ).fetchone()
    assert proj_row == (new_uuid, 1, 3)
    assert occ_row == (new_uuid, 1)
    assert oc.owner_capacity_health_snapshot()["generation_migrations"] >= before_migrations + 1


def test_prior_generation_reconciliation_settles_terminal_and_stale_intents(owner):
    project = _setup_project(owner, "prior-rec")
    directory = oc.owner_capacity_dir(project)
    projection = oc._capacity_index(directory)
    idx = project.persistence.run_index
    current_gen = oc._index_generation(idx)
    prior_gen = "uuid:prior-replaced-generation"
    dead_pid, _ = _exited_pid_with_start_time()
    stale_at = time.time() - 120.0

    idx.upsert(SubAgentTask(id="term-closed", goal="g", thought="", plan=[], status="DONE"))
    idx.upsert(SubAgentTask(id="still-running", goal="g", thought="", plan=[], status="RUNNING"))

    # 造入跨代残留：带非零版本号的已结项、仍在跑的活跃项、已退出宿主的陈旧 intent、已不存在的旧项，以及新鲜的外部 intent。
    with projection.connect(write=True) as db:
        db.executemany(
            "INSERT OR REPLACE INTO occupancy(project,run_id,active,generation,intent,version,intent_pid,intent_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                (str(project.workspace), "term-closed", 1, prior_gen, None, 7, 0, 0.0),
                (str(project.workspace), "still-running", 1, prior_gen, None, 4, 0, 0.0),
                (str(project.workspace), "stale-intent", 1, prior_gen, "stale-tok", 0, dead_pid, stale_at),
                (str(project.workspace), "absent-old", 1, prior_gen, None, 2, 0, 0.0),
            ],
        )
        db.execute(
            "UPDATE projects SET complete=0, capacity_seeded=1, inventory_after=-1, "
            "issue='previous_generation_active_unconfirmed' WHERE path=?",
            (str(project.workspace),),
        )

    before_reconciled = oc.owner_capacity_health_snapshot()["reconciled_prior_gen_runs"]
    assert not oc._seed_project_capacity(projection, idx)

    with projection.committed() as db:
        assert db.execute(
            "SELECT complete, issue FROM projects WHERE path=?",
            (str(project.workspace),),
        ).fetchone() == (1, "")
        assert db.execute(
            "SELECT active, generation, version FROM occupancy WHERE project=? AND run_id='term-closed'",
            (str(project.workspace),),
        ).fetchone() == (0, current_gen, 0)
        assert db.execute(
            "SELECT active, generation, version FROM occupancy WHERE project=? AND run_id='still-running'",
            (str(project.workspace),),
        ).fetchone() == (1, current_gen, 0)
        assert db.execute(
            "SELECT 1 FROM occupancy WHERE project=? AND run_id IN ('stale-intent','absent-old')",
            (str(project.workspace),),
        ).fetchone() is None
    assert oc.owner_capacity_health_snapshot()["reconciled_prior_gen_runs"] >= before_reconciled + 4

    # 额外验证新鲜在途跨代 intent 仍然保守保留。
    with projection.connect(write=True) as db:
        db.execute(
            "INSERT INTO occupancy(project,run_id,active,generation,intent,version,intent_pid,intent_at) "
            "VALUES (?,?,1,?,?,0,?,?)",
            (str(project.workspace), "fresh-foreign-intent", prior_gen, "fresh-tok", os.getpid(), time.time()),
        )
        db.execute("UPDATE projects SET complete=0 WHERE path=?", (str(project.workspace),))
    oc._seed_project_capacity(projection, idx)
    with projection.committed() as db:
        assert db.execute(
            "SELECT active, generation, intent FROM occupancy WHERE project=? AND run_id='fresh-foreign-intent'",
            (str(project.workspace),),
        ).fetchone() == (1, prior_gen, "fresh-tok")


def test_vanished_tmp_workspace_retires_cleanly_without_poisoning_owner(owner, tmp_path):
    healthy = _setup_project(owner, "healthy")
    vanished_empty = _setup_project(owner, "tmp-vanished-empty")
    vanished_blocked = _setup_project(owner, "tmp-vanished-blocked")
    syml = owner.workspace_dir / "runtime" / "workspaces" / "sym-check" / "subagents"
    syml.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "real-target"
    target.mkdir(exist_ok=True)
    directory = oc.owner_capacity_dir(healthy)
    projection = oc._capacity_index(directory)

    # 给 vanished_blocked 留一条未过期的真实预留（必须保留 projects.generation 以便未来对账）。
    res_decision = oc.reserve_owner_batch(vanished_blocked, count=1, run_ids=["blocked-r1"], caps={"owner": 10})
    assert res_decision is not None and res_decision.admitted

    # 给 vanished_empty 留一个陈旧 active=1 占位于 occupancy，再删除目录并置 capacity_slots=NULL 模拟现场死锁。
    with projection.connect(write=True) as db:
        db.execute(
            "INSERT INTO occupancy(project,run_id,active,generation,intent) VALUES (?,?,1,?,NULL)",
            (str(vanished_empty.workspace), "orphan-run", "uuid:dead"),
        )
        db.execute(
            "UPDATE projects SET complete=0, capacity_slots=NULL, issue='OwnerCapacityUnavailable' "
            "WHERE path IN (?, ?)",
            (str(vanished_empty.workspace), str(vanished_blocked.workspace)),
        )

    shutil.rmtree(vanished_empty.workspace)
    shutil.rmtree(vanished_blocked.workspace)
    with pytest.raises(oc.OwnerCapacityUnavailable, match="未取得容量上界"):
        oc.reserve_owner_batch(healthy, count=1, run_ids=["pre-clean"], caps={"owner": 10})

    before_retired = oc.owner_capacity_health_snapshot()["settled_vanished_projects"]
    assert not oc._maintenance_pass(projection, "")[1]
    assert oc.owner_capacity_health_snapshot()["settled_vanished_projects"] >= before_retired + 1

    with projection.committed() as db:
        assert db.execute("SELECT 1 FROM projects WHERE path=?", (str(vanished_empty.workspace),)).fetchone() is None
        assert db.execute("SELECT 1 FROM occupancy WHERE project=?", (str(vanished_empty.workspace),)).fetchone() is None
        blocked_row = db.execute(
            "SELECT complete, capacity_slots, issue FROM projects WHERE path=?",
            (str(vanished_blocked.workspace),),
        ).fetchone()
        assert blocked_row == (0, 0, "workspace_missing")

    # owner 主链路不再被 vanished tmp* 的 capacity_slots=NULL 毒害。
    admitted = oc.reserve_owner_batch(healthy, count=1, run_ids=["healthy-r1"], caps={"owner": 10})
    assert admitted is not None and admitted.admitted and admitted.owner_active == 1
    assert oc.release_owner_reservation(admitted.reservation, manager=healthy)

    # 符号链接仍保持 fail-closed，绝不当作消失目录清退。
    syml.symlink_to(target)
    with projection.connect(write=True) as db:
        db.execute("INSERT INTO projects(path,generation,complete,capacity_slots) VALUES (?,'untrusted',0,NULL)",
                   (str(syml),))
    oc._maintenance_pass(projection, "")
    with pytest.raises(oc.OwnerCapacityUnavailable):
        oc.reserve_owner_batch(healthy, count=1, run_ids=["blocked-by-symlink"], caps={"owner": 10})


def test_complete_zero_unblocks_release_reclaim_and_partial_supervision(owner):
    incomplete = _setup_project(owner, "inc-sibling", complete=False)
    requester = _setup_project(owner, "req-proj", complete=True)
    directory = oc.owner_capacity_dir(requester)
    projection = oc._capacity_index(directory)

    with projection.connect(write=True) as db:
        db.execute("UPDATE projects SET complete=0, capacity_slots=0 WHERE path=?", (str(incomplete.workspace),))

    # 先按健康 coverage 预留，随后把全局 coverage 与项目自身 complete 全置 0，验证释放与过期回收不被 PUBLICATION 阻塞。
    d_release = oc.reserve_owner_batch(incomplete, count=1, run_ids=["rel-1"], caps={"owner": 10})
    assert d_release is not None and d_release.admitted
    dead_pid, dead_start = _exited_pid_with_start_time()
    d_expire = oc.reserve_owner_batch(incomplete, count=2, run_ids=["exp-1", "exp-2"], caps={"owner": 10}, now=1000.0)
    assert d_expire is not None and d_expire.admitted
    ledger = oc._read_ledger(directory)
    ledger["reservations"][d_expire.reservation.reservation_id]["pid"] = dead_pid
    ledger["reservations"][d_expire.reservation.reservation_id]["creator_start_time"] = dead_start
    with oc._owner_transaction(directory):
        write_private_json_file_atomic_unlocked(directory / oc._LEDGER_NAME, ledger)

    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=0")

    assert oc.release_owner_reservation(d_release.reservation, manager=incomplete)
    assert oc._reclaim_expired(directory, oc._read_ledger(directory), 1400.0) == 2

    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=1")
    d_after = oc.reserve_owner_batch(requester, count=1, run_ids=["req-1"], caps={"owner": 10}, now=1400.0)
    assert d_after is not None and d_after.admitted and d_after.reclaimed == 0
    assert oc.release_owner_reservation(d_after.reservation, manager=requester)

    # 在 complete=0 的项目里留下一条有 task.json=DONE 与一条无 task.json 但 runs=(0,0) 的残留占位于 occupancy。
    task_ended = SubAgentTask(id="inc-done-file", goal="g", thought="", plan=[], status="DONE")
    incomplete.persistence.run_index.upsert(task_ended)
    (incomplete.workspace / "inc-done-file").mkdir(parents=True, exist_ok=True)
    (incomplete.workspace / "inc-done-file" / "task.json").write_text(
        json.dumps({"id": "inc-done-file", "goal": "g", "thought": "", "plan": [], "status": "DONE"}),
        encoding="utf-8",
    )
    incomplete.persistence.run_index.upsert(SubAgentTask(id="inc-done-local", goal="g", thought="", plan=[], status="DONE"))
    with incomplete.persistence.run_index.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
        db.execute("INSERT INTO inventory(run_id,done,error_type) VALUES('unknown',0,'PermissionError')")
    with projection.connect(write=True) as db:
        db.execute("UPDATE coverage SET complete=1")
        db.execute("UPDATE projects SET complete=0, capacity_slots=1 WHERE path=?", (str(incomplete.workspace),))
        db.executemany(
            "INSERT OR REPLACE INTO occupancy(project,run_id,active,generation,intent) VALUES (?,?,1,?,NULL)",
            [
                (str(incomplete.workspace), "inc-done-file", oc._index_generation(incomplete.persistence.run_index)),
                (str(incomplete.workspace), "inc-done-local", oc._index_generation(incomplete.persistence.run_index)),
            ],
        )

    oc._maintenance_pass(projection, "")
    with projection.committed() as db:
        rows = dict(
            db.execute(
                "SELECT run_id, active FROM occupancy WHERE project=? AND run_id IN ('inc-done-file','inc-done-local')",
                (str(incomplete.workspace),),
            ).fetchall()
        )
    assert rows == {"inc-done-file": 0, "inc-done-local": 0}


def test_hol_proactive_reclaim_partial_ids_pruned_pending_and_feishu_init_wake(owner):
    blocked = _setup_project(owner, "hol-blocked")
    target = _setup_project(owner, "hol-target")
    directory = oc.owner_capacity_dir(target)
    projection = oc._capacity_index(directory)
    dead_pid, dead_start = _exited_pid_with_start_time()
    wall_now = time.time()
    target_gen = oc._index_generation(target.persistence.run_index)

    reservations = {}
    for i in range(oc._RECLAIM_BATCH + 2):
        reservations[f"{i:04d}"] = {
            "workspace": str(blocked.workspace),
            "count": 1,
            "expires_at": wall_now - 100.0,
            "reserved_at": wall_now - 400.0,
            "run_ids": [f"blocked-{i:04d}"],
            "published_pending_index": True,
        }
    reservations["z-partial"] = {
        "workspace": str(target.workspace),
        "count": 2,
        "expires_at": wall_now - 90.0,
        "reserved_at": wall_now - 390.0,
        "run_ids": [],
        "pid": dead_pid,
        "creator_domain": oc._reservation_creator_domain(),
        "creator_start_time": dead_start,
        "project_generation": target_gen,
    }
    reservations["z-pruned"] = {
        "workspace": str(target.workspace),
        "count": 1,
        "expires_at": wall_now - 80.0,
        "reserved_at": wall_now - 380.0,
        "run_ids": ["already-pruned-run"],
        "published_pending_index": True,
        "pid": dead_pid,
        "creator_domain": oc._reservation_creator_domain(),
        "creator_start_time": dead_start,
        "project_generation": target_gen,
    }
    with oc._owner_transaction(directory):
        ledger = oc._read_ledger(directory)
        ledger["reservations"] = reservations
        ledger["reclaim_after"] = "0001"
        write_private_json_file_atomic_unlocked(directory / oc._LEDGER_NAME, ledger)

    before_slots = oc.owner_capacity_health_snapshot()["reclaimed_expired_slots"]
    # 验证即使全库发现完成、无未决/intent/outbox，冷启动 initialize_owner_capacity 仍能因存在过期预约唤醒维护。
    service = SimpleNamespace(workspace=target.workspace, run_index=target.persistence.run_index)
    oc.initialize_owner_capacity(service)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        with oc._MIGRATION_LOCK:
            worker_idle = directory not in oc._MIGRATION_ACTIVE
        current = oc._read_ledger(directory)["reservations"]
        if worker_idle and "z-partial" not in current and "z-pruned" not in current:
            break
        time.sleep(0.02)
    current = oc._read_ledger(directory)["reservations"]
    assert "z-partial" not in current and "z-pruned" not in current
    assert len(current) == oc._RECLAIM_BATCH + 2

    # 零 I/O 健康快照同时通过 health_metrics("execution") 暴露给 /status。
    snap = health_metrics.health_provider_snapshot("execution")["subagent_owner_capacity"]
    assert snap["reclaimed_expired_slots"] >= before_slots + 3
    assert snap["reclaimed_expired_reservations"] >= 2
    assert isinstance(snap["last_maintenance_at"], float)


@pytest.mark.parametrize(("count", "expected_slices"), [(20, 1), (70, 2)], ids=["20-single-slice", "70-two-slices"])
def test_maintain_capacity_slice_converges_when_expired_reservations_unreclaimable(owner, count, expected_slices):
    blocked = _setup_project(owner, f"cycle-blocked-{count}")
    directory = oc.owner_capacity_dir(blocked)
    projection = oc._capacity_index(directory)
    wall_now = time.time()

    reservations = {
        f"unreclaimable-{i:04d}": {
            "workspace": str(blocked.workspace),
            "count": 1,
            "expires_at": wall_now - 100.0,
            "reserved_at": wall_now - 400.0,
            "run_ids": [f"blocked-run-{i:04d}"],
            "published_pending_index": True,
        }
        for i in range(count)
    }
    with oc._owner_transaction(directory):
        ledger = oc._read_ledger(directory)
        ledger["reservations"] = reservations
        ledger.pop("reclaim_after", None)
        write_private_json_file_atomic_unlocked(directory / oc._LEDGER_NAME, ledger)

    slices = []
    for _ in range(6):
        more = oc._maintain_capacity_slice(projection, page_limit=1)
        slices.append(more)
        if not more:
            break

    assert slices[-1] is False
    assert len(slices) == expected_slices
    assert len(oc._read_ledger(directory)["reservations"]) == count

    # 下一轮独立维护巡检仍可重新扫一圈并同样有限收敛，不会永久卡死或空转。
    follow_slices = []
    for _ in range(6):
        more = oc._maintain_capacity_slice(projection, page_limit=1)
        follow_slices.append(more)
        if not more:
            break
    assert follow_slices[-1] is False
    assert len(follow_slices) == expected_slices
