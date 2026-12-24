"""R5 回退与半升级回归：7b8e2ff12 位置插入兼容、脏版本闭环失效修复、局部回填与 512 上限守恒。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from functools import partial
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundShutdown,
    commit_transition_gate,
)
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.subagents.coordination import subagent_creation_guard
from agent_py_agent.agent.subagents.direct_parent_lifecycle import DIRECT_CHILD_WAIT_ATTR
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import (
    SUBAGENT_ENDED_STATUSES,
    SUBAGENT_RECOVERY_CLOSED_STATUSES,
    SubAgentTask,
    task_status_in,
)
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndex,
    SubagentRunIndexUnavailable,
)
from agent_py_agent.agent.subagents.services.persistence.service import SubAgentPersistenceService
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot
from agent_py_agent.tests.test_r3_stop_runner_proofs import _bind_root


@pytest.fixture(autouse=True)
def _retire_test_sqlite_connections():
    yield
    sqlite_pool.retire_idle_connections(now=float("inf"))


def _base_7b8e2ff12_write_projection(db_path, task) -> None:
    """精确复现基线 7b8e2ff12 的 _write_projection 位置式 SQL，绝不触碰 stop_obligations 或 stop_index_ready。"""
    _base_7b8e2ff12_write_projections(db_path, [task])


def _base_7b8e2ff12_write_projections(db_path, tasks) -> None:
    """在单次事务中精确复现基线 7b8e2ff12 的 _write_projection 位置式 SQL。"""
    with closing(sqlite3.connect(db_path)) as raw:
        assert raw.execute("SELECT value FROM meta WHERE key='schema'").fetchone() == (4,)
        for task in tasks:
            run_id = task.id
            active = int(not task_status_in(task.status, SUBAGENT_ENDED_STATUSES))
            updated = task.updated_at or task.created_at or 0
            parent = str(task.parent_id or "").strip()
            cover_open = int(not task_status_in(task.status, SUBAGENT_RECOVERY_CLOSED_STATUSES))
            attrs = task.attributes if isinstance(task.attributes, dict) else {}
            try:
                epoch = max(0, int(attrs.get("audit_run_epoch") or 0))
            except (TypeError, ValueError):
                epoch = None
            lineage = {run_id, str(task.root_id or "").strip(), parent, str(attrs.get("conversation_task_id") or "").strip()}
            membership_rows = [(scope, "lineage", run_id) for scope in sorted(lineage) if scope]
            membership_rows.append((str(task.status or ""), "status", run_id))
            membership_rows.append(("", "thread", run_id))
            if isinstance(attrs.get(DIRECT_CHILD_WAIT_ATTR), dict) and attrs[DIRECT_CHILD_WAIT_ATTR].get("state") == "waiting":
                membership_rows.append(("", "parent_wait", run_id))

            raw.execute(
                "INSERT INTO runs VALUES (?,?,?,?,0) ON CONFLICT(run_id) DO UPDATE SET "
                "active=excluded.active,audit_epoch=excluded.audit_epoch,updated=excluded.updated,pending=0",
                (run_id, active, epoch, updated),
            )
            raw.execute("DELETE FROM membership WHERE run_id=?", (run_id,))
            raw.executemany("INSERT INTO membership VALUES (?,?,?)", membership_rows)
            raw.execute(
                "INSERT INTO run_lookup VALUES (?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                "parent_id=excluded.parent_id,cover_open=excluded.cover_open",
                (run_id, parent, cover_open),
            )
            raw.execute("DELETE FROM system_names WHERE run_id=?", (run_id,))
            raw.execute("DELETE FROM reusable WHERE run_id=?", (run_id,))
            raw.execute("DELETE FROM pending_commits WHERE run_id=?", (run_id,))
        raw.commit()


def _write_canonical_tasks(workspace, tasks: list[SubAgentTask]) -> None:
    for task in tasks:
        task_dir = workspace / task.id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "task.json").write_text(json.dumps(asdict(task)), encoding="utf-8")


def _base_7b8e2ff12_delete_run(db_path, run_id: str) -> None:
    """精确复现基线 7b8e2ff12 删除 runs/membership 而不碰 stop_obligations。"""
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("DELETE FROM membership WHERE run_id=?", (run_id,))
        raw.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
        raw.execute("DELETE FROM run_lookup WHERE run_id=?", (run_id,))
        raw.execute("DELETE FROM pending_commits WHERE run_id=?", (run_id,))
        raw.commit()


def test_base_7b8e2ff12_schema4_and_positional_inserts_compatible(tmp_path):
    """确认 runs/membership 表列布局与 schema=4 完全保持基线 7b8e2ff12 位置插入兼容。"""
    workspace = tmp_path / "runs"
    manager = SubAgentManager(workspace, workspace_root=tmp_path)
    child = manager.create_run(goal="active-before-rollback", parent_id="root-compat", root_id="root-compat", depth=1)

    db_path = manager.persistence.run_index.path
    sqlite_pool.retire_idle_connections(now=float("inf"))
    with closing(sqlite3.connect(db_path)) as raw:
        assert raw.execute("SELECT value FROM meta WHERE key='schema'").fetchone() == (4,)
        runs_cols = [row[1] for row in raw.execute("PRAGMA table_info(runs)")]
        membership_cols = [row[1] for row in raw.execute("PRAGMA table_info(membership)")]
        assert runs_cols == ["run_id", "active", "audit_epoch", "updated", "pending"]
        assert membership_cols == ["scope_id", "kind", "run_id"]

    # 直接以基线 7b8e2ff12 位置 INSERT 写入同一 DB，不得报列数错。
    manager.mutate(child.id, lambda t: (setattr(t, "status", "DONE"), setattr(t, "runner_active_attempt_id", "")))
    updated_task = manager.load(child.id)
    _base_7b8e2ff12_write_projection(db_path, updated_task)


def test_rollback_completes_513_children_fails_closed_until_repaired_across_restart(hot, monkeypatch):
    """回退期 7b8e2ff12 结项 513 条旧活跃子代理后重升级：不得信任陈旧 stop_index_ready=1 触发 512 假溢出，重启续修后全真收口。"""
    manager = hot.agent.subagents
    _bind_root(hot, "task")
    # 暂停后台维护以确定性观察回退写入 -> 重升级后的逐批修复过程。
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    children = [
        SubAgentTask(
            id=f"rb-child-{idx:03d}",
            goal=f"child-{idx:03d}",
            thought="",
            plan=[],
            status="RUNNING",
            root_id="task",
            parent_id="task",
            created_at=10.0 + idx * 0.001,
            updated_at=10.0 + idx * 0.001,
            task_workspace_dir=str(manager.workspace),
            agent_run_workspace_dir=str(manager.workspace / "agents" / f"rb-child-{idx:03d}"),
        )
        for idx in range(513)
    ]
    manager.persistence.open_subagent_stores()
    _write_canonical_tasks(manager.workspace, children)
    with manager.persistence.run_index.connect(write=True) as db:
        for child in children:
            manager.persistence.run_index.upsert(child, connection=db)
    db_path = manager.persistence.run_index.path

    # 模拟回退期 7b8e2ff12：规范文件更新为 DONE，且只用基线位置 SQL 更新 runs/membership，
    # 不更新 stop_obligations（仍为 stop_open=1）且保留 stop_index_ready=1。
    for child in children:
        child.status = "DONE"
        child.runner_active_attempt_id = ""
        child.ended_at = 50.0
    _write_canonical_tasks(manager.workspace, children)
    _base_7b8e2ff12_write_projections(db_path, children)

    sqlite_pool.retire_idle_connections(now=float("inf"))

    # 只读与可写实例在修复前均必须 fail-closed，绝不触发 512 溢出错误。
    ro_index = SubagentRunIndex(manager.workspace, read_only=True)
    assert ro_index.stop_readiness()["stop_ready"] is False
    with pytest.raises(SubagentRunIndexUnavailable) as exc:
        ro_index.stop_candidate_ids({"task": ({"task"}, "task", None)}, window=None, limit=512)
    assert exc.value.stop_backfill_pending is True

    reopened = SubAgentManager(manager.workspace, workspace_root=manager.workspace_root)
    assert reopened.persistence.run_index.stop_readiness()["stop_ready"] is False
    manifest_pending = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest_pending.get("pending_runner_freeze") is True
    assert "runner_freeze" not in manifest_pending.get("fence_errors", {})

    # 第一阶段有界修复（batch_size=128），模拟中途中止并冷重启。
    step1 = reopened.persistence.run_index.backfill_stop_obligations(reopened.persistence.load, batch_size=128)
    assert step1["stop_ready"] is False
    assert step1["processed"] == 128
    assert step1["remaining"] == 513 - 128
    assert step1["errors"] == []

    sqlite_pool.retire_idle_connections(now=float("inf"))
    restarted = SubAgentManager(manager.workspace, workspace_root=manager.workspace_root)
    assert restarted.persistence.run_index.stop_readiness()["stop_ready"] is False

    steps = 0
    while True:
        step = restarted.persistence.run_index.backfill_stop_obligations(restarted.persistence.load, batch_size=128)
        assert step["errors"] == []
        steps += 1
        if step["stop_ready"]:
            assert step["remaining"] == 0
            break
    assert steps == 4

    assert restarted.persistence.run_index.stop_readiness()["stop_ready"] is True
    selection = restarted.persistence.run_index.stop_candidate_ids(
        {"task": ({"task"}, "task", None)}, window=None, limit=512,
    )
    assert selection.complete is True
    assert selection.unique_run_ids == ()

    manifest_done = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest_done["complete"] is True
    assert manifest_done["runner_refs"] == []
    assert "runner_freeze" not in manifest_done.get("fence_errors", {})


def test_rollback_creates_new_active_child_never_omitted_and_atomic_dirty_rev_protected(tmp_path, monkeypatch):
    """回退期 7b8e2ff12 新建 RUNNING/等待子代理不得被 stop_candidate_ids 漏选；并发改写不得被旧脏版本误消。"""
    workspace = tmp_path / "runs"
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(workspace, workspace_root=tmp_path)
    hist = manager.create_run(goal="old-done", parent_id="root-b", root_id="root-b", depth=1)
    manager.mutate(hist.id, lambda t: (setattr(t, "status", "DONE"), setattr(t, "runner_active_attempt_id", ""), setattr(t, "ended_at", 10.0)))
    assert manager.persistence.run_index.stop_readiness()["stop_ready"] is True

    # 先创建新 RUNNING 子代理及带 parent_wait 的等待子代理落盘，再擦除 stop_obligations 并用基线 SQL 写入，
    # 模拟该子代理完全是在回退到 7b8e2ff12 期间新建的。
    active_child = manager.create_run(goal="base-created-running", parent_id="root-b", root_id="root-b", depth=1)
    manager.mutate(active_child.id, lambda t: setattr(t, "status", "RUNNING"))
    waiting_child = manager.create_run(goal="base-created-waiting", parent_id="root-b", root_id="root-b", depth=1)
    manager.mutate(
        waiting_child.id,
        lambda t: (
            setattr(t, "status", "WAITING"),
            t.attributes.update({DIRECT_CHILD_WAIT_ATTR: {"schema_version": "direct-child-wait.v1", "state": "waiting", "run_ids": ["x"]}}),
        ),
    )

    db_path = manager.persistence.run_index.path
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("DELETE FROM stop_obligations WHERE run_id IN (?,?)", (active_child.id, waiting_child.id))
        raw.execute("INSERT OR REPLACE INTO meta VALUES ('stop_index_ready', 1)")
        raw.commit()
    _base_7b8e2ff12_write_projection(db_path, manager.load(active_child.id))
    _base_7b8e2ff12_write_projection(db_path, manager.load(waiting_child.id))

    # 重升级读取必须 fail-closed，绝不返回漏选的 ()。
    reopened = SubAgentManager(workspace, workspace_root=tmp_path)
    assert reopened.persistence.run_index.stop_readiness()["stop_ready"] is False
    with pytest.raises(SubagentRunIndexUnavailable) as exc:
        reopened.persistence.run_index.stop_candidate_ids({"root-b": ({"root-b"}, "root-b", None)}, window=None, limit=512)
    assert exc.value.stop_backfill_pending is True

    # 验证原子 dirty_rev 核销保护：如果在读取脏批次后、写入修复前 runs/membership 再次被修改，
    # 必须保留更新后的脏记录而不是误消。
    orig_load = reopened.persistence.load
    raced_once = []

    def racing_load(run_id: str):
        task = orig_load(run_id)
        if run_id == active_child.id and not raced_once:
            raced_once.append(run_id)
            _base_7b8e2ff12_write_projection(db_path, task)
        return task

    race_step = reopened.persistence.run_index.backfill_stop_obligations(racing_load, batch_size=64)
    assert raced_once == [active_child.id]
    assert race_step["stop_ready"] is False
    assert race_step["remaining"] >= 1

    # 再跑一次干净的修复批次后全部收敛。
    final_step = reopened.persistence.run_index.backfill_stop_obligations(reopened.persistence.load, batch_size=64)
    assert final_step["stop_ready"] is True and final_step["errors"] == []

    sel = reopened.persistence.run_index.stop_candidate_ids(
        {"root-b": ({"root-b"}, "root-b", None)}, window=None, limit=512,
    )
    assert set(sel.unique_run_ids) == {active_child.id, waiting_child.id}


def test_partial_upgrade_from_base_does_not_mark_stop_index_ready_prematurely(tmp_path, monkeypatch):
    """NEON-P1-02 / ASTRA-P1-01：schema=4 半迁移旧库（complete=0 且 runs 已有旧行）完成 inventory 后不得提前置 stop_index_ready=1。"""
    workspace = tmp_path / "runs"
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(workspace, workspace_root=tmp_path)

    # 造 70 条已进入 runs 且 inventory done=1 的既有行（>64 以同步验证 _maintain_run_index 多阶段预算），
    # 再造 2 条尚未完成 inventory（done=0）的活跃行。
    preexisting = []
    for i in range(70):
        t = manager.create_run(goal=f"pre-{i:03d}", parent_id="root-partial", root_id="root-partial", depth=1)
        preexisting.append(t)
    pending_inv = [
        manager.create_run(goal=f"inv-{i}", parent_id="root-partial", root_id="root-partial", depth=1)
        for i in range(2)
    ]

    db_path = manager.persistence.run_index.path
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("DROP TABLE IF EXISTS stop_obligations")
        raw.execute("DROP TABLE IF EXISTS stop_index_backfill")
        raw.execute("DROP TABLE IF EXISTS stop_dirty_runs")
        for trig in (
            "stop_dirty_runs_insert",
            "stop_dirty_runs_update",
            "stop_dirty_runs_delete",
            "stop_dirty_membership_insert",
            "stop_dirty_membership_update",
            "stop_dirty_membership_delete",
        ):
            raw.execute(f"DROP TRIGGER IF EXISTS {trig}")
        raw.execute("DELETE FROM meta WHERE key IN ('stop_index_ready', 'stop_dirty_seq', 'stop_projection_revision')")
        raw.execute("DELETE FROM inventory")
        for t in preexisting:
            raw.execute("INSERT INTO inventory(run_id, done, error_type) VALUES (?, 1, '')", (t.id,))
        for t in pending_inv:
            raw.execute("INSERT INTO inventory(run_id, done, error_type) VALUES (?, 0, '')", (t.id,))
        raw.execute("INSERT OR REPLACE INTO meta VALUES ('complete', 0)")
        raw.execute("INSERT OR REPLACE INTO meta VALUES ('inventory_ready', 1)")
        raw.execute("INSERT OR REPLACE INTO meta VALUES ('offset', 70)")
        raw.commit()

    sqlite_pool.retire_idle_connections(now=float("inf"))
    reopened = SubAgentManager(workspace, workspace_root=tmp_path)
    idx = reopened.persistence.run_index
    with idx.committed() as db:
        assert db.execute("SELECT 1 FROM stop_index_backfill WHERE id=1").fetchone() == (1,)
        assert db.execute("SELECT value FROM meta WHERE key='stop_index_ready'").fetchone() == (0,)

    # 1) backfill() 完成剩余 inventory（complete 0 -> 1）时，stop_index_ready 仍必须为 0。
    bf = idx.backfill(reopened.persistence.load, batch_size=64)
    assert bf["complete"] is True
    assert idx.stop_readiness()["stop_ready"] is False
    with pytest.raises(SubagentRunIndexUnavailable) as exc:
        idx.stop_candidate_ids({"root-partial": ({"root-partial"}, "root-partial", None)}, window=None, limit=512)
    assert exc.value.stop_backfill_pending is True

    # 2) 验证 _maintain_run_index 在库存收敛后能续跑多轮 stop_obligations 回填直至 stop_ready=True。
    reopened.persistence._maintain_run_index()
    assert idx.stop_readiness()["stop_ready"] is True
    sel = idx.stop_candidate_ids({"root-partial": ({"root-partial"}, "root-partial", None)}, window=None, limit=512)
    assert len(sel.unique_run_ids) == 72


def test_partial_upgrade_commit_inventory_source_does_not_mark_stop_index_ready_prematurely(tmp_path, monkeypatch):
    """验证 _commit_inventory_source() 路径在存在 stop_index_backfill 时同样不会提前置 stop_index_ready=1。"""
    workspace = tmp_path / "runs"
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(workspace, workspace_root=tmp_path)
    pre = manager.create_run(goal="pre", parent_id="root-prep", root_id="root-prep", depth=1)
    rem = manager.create_run(goal="rem", parent_id="root-prep", root_id="root-prep", depth=1)

    db_path = manager.persistence.run_index.path
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("DROP TABLE IF EXISTS stop_obligations")
        raw.execute("DROP TABLE IF EXISTS stop_index_backfill")
        raw.execute("DROP TABLE IF EXISTS stop_dirty_runs")
        raw.execute("DELETE FROM meta WHERE key IN ('stop_index_ready', 'stop_dirty_seq', 'stop_projection_revision')")
        raw.execute("DELETE FROM inventory")
        raw.execute("INSERT INTO inventory(run_id, done, error_type) VALUES (?, 1, '')", (pre.id,))
        raw.execute("INSERT INTO inventory(run_id, done, error_type) VALUES (?, 0, '')", (rem.id,))
        raw.execute("INSERT OR REPLACE INTO meta VALUES ('complete', 0)")
        raw.execute("INSERT OR REPLACE INTO meta VALUES ('inventory_ready', 1)")
        raw.execute("INSERT OR REPLACE INTO meta VALUES ('offset', 1)")
        raw.commit()

    sqlite_pool.retire_idle_connections(now=float("inf"))
    svc = SubAgentPersistenceService(
        SimpleNamespace(workspace=workspace, creation_guard=partial(subagent_creation_guard, workspace)),
        start_maintenance=False,
    )
    control = BackgroundShutdown()

    def commit(op):
        with control.commit_scope():
            return commit_transition_gate(op, owner="local/main", watermark="test-partial-commit")

    res = svc.backfill_run_index(batch_size=64, commit=commit)
    assert res["complete"] is True
    assert svc.run_index.stop_readiness()["stop_ready"] is False
    with pytest.raises(SubagentRunIndexUnavailable) as exc:
        svc.run_index.stop_candidate_ids({"root-prep": ({"root-prep"}, "root-prep", None)}, window=None, limit=512)
    assert exc.value.stop_backfill_pending is True

    # 完成 stop 回填后恢复。
    done = svc.run_index.backfill_stop_obligations(svc.load, batch_size=64)
    assert done["stop_ready"] is True
    sel = svc.run_index.stop_candidate_ids({"root-prep": ({"root-prep"}, "root-prep", None)}, window=None, limit=512)
    assert set(sel.unique_run_ids) == {pre.id, rem.id}


def test_unstamped_head_db_bootstraps_once_and_preserves_cursor_across_restart(tmp_path, monkeypatch):
    """未打标的旧 HEAD 库（已有 stop_obligations 与 stop_index_ready=1 但缺触发器/修订号）首次打开必须自举核验，完成后重启不再重扫。"""
    workspace = tmp_path / "runs"
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(workspace, workspace_root=tmp_path)
    ended = manager.create_run(goal="ended-unstamped", parent_id="root-u", root_id="root-u", depth=1)
    manager.mutate(ended.id, lambda t: (setattr(t, "status", "DONE"), setattr(t, "runner_active_attempt_id", ""), setattr(t, "ended_at", 12.0)))
    new_active = manager.create_run(goal="active-unstamped", parent_id="root-u", root_id="root-u", depth=1)

    db_path = manager.persistence.run_index.path
    # 模拟旧无修订号 HEAD 部署期间回退 7b8e2ff12 修改过数据（无触发器保护，stop_index_ready 仍为 1）。
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("DROP TABLE IF EXISTS stop_dirty_runs")
        for trig in (
            "stop_dirty_runs_insert",
            "stop_dirty_runs_update",
            "stop_dirty_runs_delete",
            "stop_dirty_membership_insert",
            "stop_dirty_membership_update",
            "stop_dirty_membership_delete",
        ):
            raw.execute(f"DROP TRIGGER IF EXISTS {trig}")
        raw.execute("DELETE FROM meta WHERE key IN ('stop_dirty_seq', 'stop_projection_revision')")
        raw.execute("DELETE FROM stop_obligations WHERE run_id=?", (new_active.id,))
        raw.execute("INSERT OR REPLACE INTO meta VALUES ('stop_index_ready', 1)")
        raw.commit()

    sqlite_pool.retire_idle_connections(now=float("inf"))
    # 只读实例也能立即识别未打标库为未就绪。
    assert SubagentRunIndex(workspace, read_only=True).stop_readiness()["stop_ready"] is False

    reopened = SubAgentManager(workspace, workspace_root=tmp_path)
    assert reopened.persistence.run_index.stop_readiness()["stop_ready"] is False
    step1 = reopened.persistence.run_index.backfill_stop_obligations(reopened.persistence.load, batch_size=1)
    assert step1["stop_ready"] is False and step1["cursor"]

    # 冷重启保留游标并完成余量，之后再重启无需回填。
    sqlite_pool.retire_idle_connections(now=float("inf"))
    restarted = SubAgentManager(workspace, workspace_root=tmp_path)
    step2 = restarted.persistence.run_index.backfill_stop_obligations(restarted.persistence.load, batch_size=64)
    assert step2["stop_ready"] is True

    sqlite_pool.retire_idle_connections(now=float("inf"))
    clean_restart = SubAgentManager(workspace, workspace_root=tmp_path)
    assert clean_restart.persistence.run_index.stop_readiness()["stop_ready"] is True
    sel = clean_restart.persistence.run_index.stop_candidate_ids(
        {"root-u": ({"root-u"}, "root-u", None)}, window=None, limit=512,
    )
    assert sel.unique_run_ids == (new_active.id,)


def test_rollback_deleted_run_repairs_cleanly_and_unrelated_root_progress_preserved(tmp_path, monkeypatch):
    """回退删除 runs/membership 可干净修复不报 FileNotFoundError；正常 HEAD mark_pending 不阻塞无关根停止选择。"""
    workspace = tmp_path / "runs"
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(workspace, workspace_root=tmp_path)
    keep = manager.create_run(goal="keep-active", parent_id="root-keep", root_id="root-keep", depth=1)
    doomed = manager.create_run(goal="deleted-under-base", parent_id="root-del", root_id="root-del", depth=1)

    # 1) 正常 HEAD：root-del 处于 mark_pending（pending=1），无关 root-keep 仍可正常完成 stop_candidate_ids。
    manager.persistence.run_index.mark_pending(doomed.id, task=doomed)
    sel_unrelated = manager.persistence.run_index.stop_candidate_ids(
        {"root-keep": ({"root-keep"}, "root-keep", None)}, window=None, limit=512,
    )
    assert sel_unrelated.unique_run_ids == (keep.id,)
    manager.persistence.run_index.upsert(doomed)

    # 2) 回退 7b8e2ff12 删除 doomed：触发器记录脏账本；修复后清除陈旧 stop_obligations 并保留 keep。
    db_path = manager.persistence.run_index.path
    _base_7b8e2ff12_delete_run(db_path, doomed.id)
    assert manager.persistence.run_index.stop_readiness()["stop_ready"] is False

    # 在修复完成前，无关根的实时 upsert 仍可推进且绝不会提前把 stop_index_ready 置回 1。
    extra = manager.create_run(goal="live-during-dirty", parent_id="root-keep", root_id="root-keep", depth=1)
    assert manager.persistence.run_index.stop_readiness()["stop_ready"] is False

    repair = manager.persistence.run_index.backfill_stop_obligations(manager.persistence.load, batch_size=64)
    assert repair["stop_ready"] is True and repair["errors"] == []
    sel_del = manager.persistence.run_index.stop_candidate_ids(
        {"root-del": ({"root-del"}, "root-del", None)}, window=None, limit=512,
    )
    assert sel_del.unique_run_ids == ()
    sel_keep = manager.persistence.run_index.stop_candidate_ids(
        {"root-keep": ({"root-keep"}, "root-keep", None)}, window=None, limit=512,
    )
    assert set(sel_keep.unique_run_ids) == {keep.id, extra.id}


def test_genuine_513_active_children_after_repair_still_fails_closed_on_512_overflow(hot, monkeypatch):
    """512 上限本身不得放宽：修复后若确实有 513 条活跃子代理，仍必须 fail-closed 报超限而非静默截断。"""
    manager = hot.agent.subagents
    _bind_root(hot, "task")
    children = [
        SubAgentTask(
            id=f"live-child-{idx:03d}",
            goal=f"live-{idx:03d}",
            thought="",
            plan=[],
            status="RUNNING",
            root_id="task",
            parent_id="task",
            created_at=10.0 + idx * 0.001,
            updated_at=10.0 + idx * 0.001,
            task_workspace_dir=str(manager.workspace),
            agent_run_workspace_dir=str(manager.workspace / "agents" / f"live-child-{idx:03d}"),
        )
        for idx in range(513)
    ]
    _write_canonical_tasks(manager.workspace, children)
    with manager.persistence.run_index.connect(write=True) as db:
        for child in children:
            manager.persistence.run_index.upsert(child, connection=db)

    with pytest.raises(SubagentRunIndexUnavailable) as exc:
        manager.persistence.run_index.stop_candidate_ids(
            {"task": ({"task"}, "task", None)}, window=None, limit=512, fail_on_overflow=True,
        )
    assert exc.value.stop_backfill_pending is False

    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] is False
    assert "runner_freeze" in manifest.get("fence_errors", {})
