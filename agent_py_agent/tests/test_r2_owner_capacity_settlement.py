"""Owner 容量回收仅在原规范守卫下发表终态，缩短本地 SQLite 写事务。"""
import os
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from threading import get_ident
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence import run_index
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    _clean_supervision_state,
    _local_active,
    _manager,
    _occupancy,
    _project_row,
    _projection,
)
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    test_t81_terminal_runs_settle_and_stale_nonterminal_run_is_surfaced_not_released as assert_owner_sweep,
)
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    unsupervised_project as _owner_project_fixture,
)

owner_project_fixture = _owner_project_fixture


def test_owner_sweep_prepares_before_writer_and_stages_capacity_atomically(owner_project_fixture, monkeypatch, caplog):
    case = owner_project_fixture
    manager = case.manager
    workspace = manager.persistence.run_index.workspace
    index_class = run_index.SubagentRunIndex
    original_transaction = index_class._tracked_transaction
    original_prepare = index_class._prepare_projection
    original_stage = oc.stage_capacity_changes
    original_dumps = run_index.json.dumps
    observer_thread = get_ident()
    current_tx = None
    preparing_id = None
    preparation = []
    encoding = []
    staged = []

    @contextmanager
    def tracked(self, *, immediate):
        nonlocal current_tx
        observe = immediate and self.workspace == workspace and get_ident() == observer_thread
        try:
            with original_transaction(self, immediate=immediate) as db:
                if observe:
                    assert db.in_transaction
                    current_tx = db
                yield db
        finally:
            if observe:
                current_tx = None

    def prepare(self, task):
        nonlocal preparing_id
        if self.workspace != workspace or get_ident() != observer_thread:
            return original_prepare(self, task)
        preparing_id = task.id
        preparation.append((task.id, current_tx is not None and current_tx.in_transaction))
        try:
            return original_prepare(self, task)
        finally:
            preparing_id = None

    def dumps(*args, **kwargs):
        if get_ident() == observer_thread and preparing_id is not None:
            encoding.append((preparing_id, current_tx is not None and current_tx.in_transaction))
        return original_dumps(*args, **kwargs)

    def stage(index, local, changes):
        if index.workspace != workspace or get_ident() != observer_thread:
            return original_stage(index, local, changes)
        assert local is None and (current_tx is None or not current_tx.in_transaction)
        [(run_id, row)] = changes.items()
        assert row == (0,)
        assert _local_active(manager, run_id) == (1,)
        assert _occupancy(manager, run_id) == (1, None)
        intent = original_stage(index, local, changes)
        active, token = _occupancy(manager, run_id)
        assert active == 1 and token and intent is not None
        staged.append(run_id)
        return intent

    monkeypatch.setattr(index_class, "_tracked_transaction", tracked)
    monkeypatch.setattr(index_class, "_prepare_projection", prepare)
    monkeypatch.setattr(run_index, "json", SimpleNamespace(dumps=dumps))
    monkeypatch.setattr(oc, "stage_capacity_changes", stage)

    assert_owner_sweep(case, caplog)

    assert set(staged) == {case.done, case.cancelled}
    assert (sorted(preparation), encoding) == (
        sorted([(case.done, False), (case.cancelled, False)]),
        [(case.done, False)],
    )


def test_owner_settlement_recovers_intent_after_local_commit(owner_project_fixture, monkeypatch):
    case = owner_project_fixture
    manager = case.manager
    service = manager.persistence
    projection = _projection(manager)
    run_id = case.done

    class InterruptedSettlement(RuntimeError):
        """模拟本地提交已完成，owner 阶段尚未开始。"""

    def interrupt_settlement(intent):
        assert intent[-1] == {run_id: (0,)}
        assert _local_active(manager, run_id) == (0,)
        active, token = _occupancy(manager, run_id)
        assert active == 1 and token
        raise InterruptedSettlement

    with monkeypatch.context() as patches:
        patches.setattr(oc, "settle_capacity_changes", interrupt_settlement)
        with pytest.raises(InterruptedSettlement):
            oc._settle_or_classify_run(service, run_id, now=0)

    # 原库存写序处理已提交终态及残余意图，重放也不再次扣减仍活跃的名额。
    for _ in range(2):
        oc._seed_project_capacity(projection, service.run_index)
        assert _local_active(manager, run_id) == (0,)
        assert _occupancy(manager, run_id) == (0, None)
        assert _occupancy(manager, case.stuck) == (1, None)


def _outbox_rows(manager):
    with manager.persistence.run_index.committed() as db:
        return db.execute("SELECT run_id, version, active FROM capacity_outbox ORDER BY run_id").fetchall()


def _subproc_flags():
    gil_disabled = hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled()
    return ["-X", "gil=0"] if os.getenv("PYTHON_GIL") == "0" or gil_disabled else []


def test_pre_stage_maintenance_commit_settle_interleave_preserves_and_converges(tmp_path, monkeypatch):
    """P1-01 回归：pre-stage 与 .run-index 提交之间发生正常维护时，活跃预占不被误删，且版本化 outbox 兜底必收敛。"""
    manager = _manager(tmp_path, "capacity-project")
    index = manager.persistence.run_index
    manager.create_run(goal="baseline", root_id="root", parent_id="root")
    projection = _projection(manager)
    for _ in range(2):
        oc._seed_project_capacity(projection, index)
    assert _project_row(manager) == (1, "")

    observed = {}
    orig_stage = oc.stage_capacity_changes

    def pause_during_stage(idx, local, changes):
        assert local is None
        assert index._pool._write_gate.active_writers == 0
        intent = orig_stage(idx, local, changes)
        if idx is index and intent and any(val == (1,) for val in changes.values()) and not observed:
            rid = next(iter(changes))
            observed["id"] = rid
            observed["before_maintenance"] = _occupancy(manager, rid)
            oc._seed_project_capacity(projection, index)
            observed["after_maintenance"] = _occupancy(manager, rid)
        return intent

    with monkeypatch.context() as patches:
        patches.setattr(oc, "stage_capacity_changes", pause_during_stage)
        child = manager.create_run(goal="new", root_id="root", parent_id="root")

    assert observed["id"] == child.id
    assert observed["before_maintenance"][0] == 1 and observed["before_maintenance"][1]
    assert observed["after_maintenance"] == observed["before_maintenance"]
    assert _local_active(manager, child.id) == (1,)
    assert _occupancy(manager, child.id) == (1, None)
    assert _outbox_rows(manager) == []
    for _ in range(2):
        oc._seed_project_capacity(projection, index)
        assert _occupancy(manager, child.id) == (1, None)
    assert index.active_counts()[0] == 2
    assert oc.owner_active_count(manager) == 2
    assert _project_row(manager) == (1, "")

    # 额外验证：即便外部维护在 settle 之前清掉了预占行，post-commit settle 仍按已提交 outbox 版本原地补写并核销。
    orig_settle = oc.settle_capacity_changes

    def drop_occupancy_then_settle(intent):
        proj, project, _gen, _token, changes = intent
        with proj.connect(write=True) as db:
            for rid in changes:
                db.execute("DELETE FROM occupancy WHERE project=? AND run_id=?", (project, rid))
        return orig_settle(intent)

    with monkeypatch.context() as patches:
        patches.setattr(oc, "settle_capacity_changes", drop_occupancy_then_settle)
        third = manager.create_run(goal="reapply", root_id="root", parent_id="root")

    assert _local_active(manager, third.id) == (1,)
    assert _occupancy(manager, third.id) == (1, None)
    assert _outbox_rows(manager) == []
    assert index.active_counts()[0] == 3
    assert oc.owner_active_count(manager) == 3


def test_crash_recovery_all_three_boundaries_converge_unnested(tmp_path, monkeypatch):
    """P1-01 三断点恢复回归：pre-stage 后、project 提交后、owner 确认前中断，非嵌套维护均精确收敛。"""
    manager = _manager(tmp_path, "crash-project")
    index = manager.persistence.run_index
    projection = _projection(manager)
    primer = manager.create_run(goal="primer", root_id="root", parent_id="root")
    for _ in range(2):
        oc._seed_project_capacity(projection, index)
    assert _project_row(manager) == (1, "")

    stage_locals = []
    orig_stage = oc.stage_capacity_changes

    def assert_unnested_stage(idx, local, changes):
        if idx.workspace == index.workspace:
            assert local is None
            assert index._pool._write_gate.active_writers == 0
            stage_locals.append(local)
        return orig_stage(idx, local, changes)

    monkeypatch.setattr(oc, "stage_capacity_changes", assert_unnested_stage)

    # 断点 1：pre-stage 已写 occupancy(active=1, intent)，但在 .run-index 提交前进程崩溃退出。
    crash_pre = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

orig = oc.stage_capacity_changes
def crash_after_stage(idx, local, changes):
    assert local is None
    res = orig(idx, local, changes)
    os._exit(73)
oc.stage_capacity_changes = crash_after_stage
SubagentRunIndex(Path(sys.argv[1]), capacity_directory=Path(sys.argv[2])).mark_pending("crash-pt1")
"""
    res1 = subprocess.run(
        [sys.executable, *_subproc_flags(), "-c", crash_pre, str(manager.workspace), str(projection.workspace)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert res1.returncode == 73, res1.stderr
    assert _local_active(manager, "crash-pt1") is None
    assert _occupancy(manager, "crash-pt1")[0] == 1 and _occupancy(manager, "crash-pt1")[1]
    assert oc.owner_active_count(manager) == 2

    oc._seed_project_capacity(projection, index)
    assert _occupancy(manager, "crash-pt1") is None
    assert _outbox_rows(manager) == []
    assert index.active_counts()[0] == 1
    assert oc.owner_active_count(manager) == 1
    assert _project_row(manager) == (1, "")

    # 断点 2：.run-index 已提交 runs(active=1) + capacity_outbox，但在 owner settle 前进程崩溃（含无 pre-stage 的情况）。
    crash_post_commit = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

idx = SubagentRunIndex(Path(sys.argv[1]), capacity_directory=Path(sys.argv[2]))
orig_stage = oc.stage_capacity_changes
def crash_before_post_stage(*args):
    os._exit(74)
oc.stage_capacity_changes = crash_before_post_stage
with idx.connect(write=True) as db:
    idx.upsert(SubAgentTask(id="crash-pt2", goal="g", thought="", plan=[], status="RUNNING"), connection=db)
"""
    res2 = subprocess.run(
        [sys.executable, *_subproc_flags(), "-c", crash_post_commit, str(manager.workspace), str(projection.workspace)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert res2.returncode == 74, res2.stderr
    assert _local_active(manager, "crash-pt2") == (1,)
    assert _occupancy(manager, "crash-pt2") is None
    assert [row[0] for row in _outbox_rows(manager)] == ["crash-pt2"]

    oc._seed_project_capacity(projection, index)
    assert _occupancy(manager, "crash-pt2") == (1, None)
    assert _outbox_rows(manager) == []
    assert index.active_counts()[0] == 2
    assert oc.owner_active_count(manager) == 2
    assert _project_row(manager) == (1, "")

    # 断点 3：owner settle 已更新 occupancy，但在核销 capacity_outbox 前中断（模拟维护/确认前崩溃）。
    orig_ack = index._ack_capacity_outbox

    def skip_ack(_confirmed):
        raise RuntimeError("simulated crash before outbox ack")

    with monkeypatch.context() as patches:
        patches.setattr(index, "_ack_capacity_outbox", skip_ack)
        with pytest.raises(RuntimeError, match="simulated crash before outbox ack"):
            index.upsert(SubAgentTask(id=primer.id, goal="primer", thought="", plan=[], status="DONE"))

    assert _local_active(manager, primer.id) == (0,)
    assert _occupancy(manager, primer.id) == (0, None)
    assert [row[0] for row in _outbox_rows(manager)] == [primer.id]

    # 维护再次运行（同样验证中途打断 ack 后重跑）应幂等收敛且不重算名额。
    with monkeypatch.context() as patches:
        patches.setattr(index, "_ack_capacity_outbox", skip_ack)
        with pytest.raises(RuntimeError, match="simulated crash before outbox ack"):
            oc._seed_project_capacity(projection, index)

    monkeypatch.setattr(index, "_ack_capacity_outbox", orig_ack)
    oc._seed_project_capacity(projection, index)
    assert _outbox_rows(manager) == []
    assert _occupancy(manager, primer.id) == (0, None)
    assert _occupancy(manager, "crash-pt2") == (1, None)
    assert index.active_counts()[0] == 1
    assert oc.owner_active_count(manager) == 1
    assert _project_row(manager) == (1, "")
    assert stage_locals and all(item is None for item in stage_locals)


def test_r2_01_late_maintenance_snapshot_cannot_resurrect_discarded_run_and_tombstone_prunes_safely(
    tmp_path, monkeypatch,
):
    """Astra R2-01 回归：V4 维护快照晚于 V5 discard_unpublished 到达时绝不重新占位；安全期后可清理墓碑。"""
    import threading
    import time

    manager = _manager(tmp_path, "r2-01-project")
    index = manager.persistence.run_index
    projection = _projection(manager)

    # 1) 已有 2 条真实活跃运行，先收敛项目与 owner 容量至 2。
    manager.create_run(goal="live-1", root_id="root", parent_id="root")
    manager.create_run(goal="live-2", root_id="root", parent_id="root")
    for _ in range(2):
        oc._seed_project_capacity(projection, index)
    assert index.active_counts()[0] == 2
    assert oc.owner_active_count(manager) == 2
    assert _project_row(manager) == (1, "")

    # 2) 创建第 3 条运行：模拟在 .run-index 提交 V4 active=1 outbox 后退出（canonical 从未发表），
    #    owner 库中保留 pre-stage intent。
    run3_id = "subagent-r201-run3"
    run3_ws = tmp_path / "r2-01-project" / "r3-ws"
    run3_task = SubAgentTask(
        id=run3_id,
        goal="r201-pending",
        thought="",
        plan=[],
        status="RUNNING",
        root_id="root",
        parent_id="root",
        task_dir=str(manager.workspace / run3_id),
        task_workspace_dir=str(run3_ws),
        agent_run_workspace_dir=str(run3_ws),
    )

    def skip_settle(_intent):
        return None

    with monkeypatch.context() as patches:
        patches.setattr(oc, "settle_capacity_changes", skip_settle)
        index.mark_pending(run3_id, task=run3_task)

    assert _local_active(manager, run3_id) == (1,)
    assert _occupancy(manager, run3_id)[0] == 1 and _occupancy(manager, run3_id)[1]
    outbox_before = _outbox_rows(manager)
    assert len(outbox_before) == 1 and outbox_before[0][0] == run3_id and outbox_before[0][2] == 1
    v_stale = outbox_before[0][1]

    # 3) 维护线程读到 V4 快照（Step 2 完成）后、获取 capacity.sqlite3 写锁（Step 3）之前暂停。
    snapshot_taken = threading.Event()
    resume_maintenance = threading.Event()
    orig_connect = projection.connect

    def pause_before_step3(*, write: bool = False):
        if write and not snapshot_taken.is_set():
            snapshot_taken.set()
            assert resume_maintenance.wait(10.0), "timed out waiting to resume stale maintenance"
        return orig_connect(write=write)

    with monkeypatch.context() as patches:
        patches.setattr(projection, "connect", pause_before_step3)
        maint_thread = threading.Thread(target=oc._seed_project_capacity, args=(projection, index), daemon=True)
        maint_thread.start()
        try:
            assert snapshot_taken.wait(10.0)

            # 4) 在维护持有 V4 快照期间，另一恢复路径确认 run3 从未发表并在 V5 执行 discard_unpublished。
            recovery = manager.persistence.recover_pending_run_index()
            assert recovery == {"recovered": 0, "discarded": 1, "errors": []}
            assert _local_active(manager, run3_id) is None
            assert _outbox_rows(manager) == []
            with index.committed() as ldb:
                v_discard = ldb.execute("SELECT value FROM meta WHERE key='capacity_version_seq'").fetchone()[0]
            assert v_discard > v_stale

            # 即使在 V4 维护快照仍挂起期间推进时钟超过保留期并跑额外维护，也不能过早删掉墓碑。
            real_time = time.time
            with monkeypatch.context() as time_patch:
                time_patch.setattr(oc.time, "time", lambda: real_time() + oc._TOMBSTONE_RETENTION_SECONDS + 30.0)
                oc._seed_project_capacity(projection, index)
            with projection.committed() as db:
                tomb = db.execute(
                    "SELECT active, intent, version, deleted FROM occupancy WHERE project=? AND run_id=?",
                    (str(index.workspace.resolve()), run3_id),
                ).fetchone()
            assert tomb == (0, None, v_discard, 1)
        finally:
            # 5) 放行持 V4 快照的陈旧维护线程，它必须被 V5 墓碑版本护栏拒绝，绝不重新激活 run3。
            resume_maintenance.set()
            maint_thread.join(10.0)
            assert not maint_thread.is_alive()

    # 6) 再跑 3 轮常规对账维护，断言两库活跃均为 2、outbox 为空、且 occupancy 保持非活跃。
    for _ in range(3):
        oc._seed_project_capacity(projection, index)
    assert index.active_counts()[0] == 2
    assert oc.owner_active_count(manager) == 2
    assert _outbox_rows(manager) == []
    assert _project_row(manager) == (1, "")
    occ_after = _occupancy(manager, run3_id)
    assert occ_after == (0, None), occ_after

    # 7) 当证明已无在途维护快照且超过保留期、outbox 为空后，墓碑被安全分批清理，计数仍精确为 2。
    real_time = time.time
    with monkeypatch.context() as time_patch:
        time_patch.setattr(oc.time, "time", lambda: real_time() + oc._TOMBSTONE_RETENTION_SECONDS + 60.0)
        oc._seed_project_capacity(projection, index)
    assert _occupancy(manager, run3_id) is None
    assert index.active_counts()[0] == 2
    assert oc.owner_active_count(manager) == 2

    # 8) 同理验证：V5 落盘后即便再收到迟到的 V4 post-commit stage+settle 重放，也绝不复活。
    with projection.connect(write=True) as db:
        oc._set_run_occupancy(
            db, str(index.workspace.resolve()), oc._index_generation(index), run3_id, None, version=v_discard,
        )
    with oc._bind_stage_versions({run3_id: v_stale}):
        stale_intent = oc.stage_capacity_changes(index, None, {run3_id: (1,)})
    assert _occupancy(manager, run3_id) == (0, None)
    with oc._bind_settlement_versions({run3_id: v_stale}, {}):
        oc.settle_capacity_changes(stale_intent)
    assert oc.owner_active_count(manager) == 2
    assert _occupancy(manager, run3_id) == (0, None)

    with projection.committed() as db:
        assert db.execute("PRAGMA user_version").fetchone() == (4,)


def test_f2_cross_process_tombstone_prune_epoch_blocks_late_reader_and_post_prune_replay(tmp_path, monkeypatch):
    """F2 回归：跨进程读者持 V4 快照跨越墓碑清理期后，清理代次护栏使其失效并重采样，且清理后旧 stage/settle 重放绝不复活。"""
    import time

    manager = _manager(tmp_path, "f2-cross-proc")
    index = manager.persistence.run_index
    projection = _projection(manager)
    project = str(index.workspace.resolve())

    for goal in ("active-one", "active-two"):
        manager.create_run(goal=goal, root_id="root", parent_id="root")
    oc._seed_project_capacity(projection, index)

    # 子进程 1：提交本地 V4 active=1 outbox 后、owner settle 前退出，留下待恢复占位与 pre-stage intent。
    child_code = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import _manager

p = Path(sys.argv[1])
m = _manager(p, "f2-cross-proc")
def stop_at_local_commit(intent):
    (p / "runid").write_text(next(iter(intent[-1])))
    os._exit(75)
oc.settle_capacity_changes = stop_at_local_commit
m.create_run(goal="not-yet-published", root_id="root", parent_id="root")
"""
    res_child = subprocess.run(
        [sys.executable, *_subproc_flags(), "-c", child_code, str(tmp_path)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert res_child.returncode == 75, res_child.stderr
    rid = (tmp_path / "runid").read_text()
    v_stale = _outbox_rows(manager)[0][1]

    # 子进程 2：独立进程读到 V4 快照后，在 Step 3 获取 capacity.sqlite3 写锁之前暂停。
    reader_code = """
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

idx = SubagentRunIndex(Path(sys.argv[1]), capacity_directory=Path(sys.argv[2]))
pr = oc._capacity_index(Path(sys.argv[2]))
orig = pr.connect
@contextmanager
def wait_write(*args, **kwargs):
    if kwargs.get("write"):
        print("snapshot-ready", flush=True)
        assert sys.stdin.readline().strip() == "resume"
    with orig(*args, **kwargs) as conn:
        yield conn
with patch.object(pr, "connect", wait_write):
    oc._seed_project_capacity(pr, idx)
"""
    with subprocess.Popen(
        [sys.executable, *_subproc_flags(), "-c", reader_code, str(index.workspace), str(oc.owner_capacity_dir(manager))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as proc:
        try:
            assert proc.stdout.readline().strip() == "snapshot-ready", proc.stderr.read()

            # 恢复方撤销未发表运行并写入 V5 墓碑，随后跨过保留期清理该墓碑并推进 prune_epoch。
            recovery = manager.persistence.recover_pending_run_index()
            assert recovery == {"recovered": 0, "discarded": 1, "errors": []}
            with index.committed() as ldb:
                v_discard = ldb.execute("SELECT value FROM meta WHERE key='capacity_version_seq'").fetchone()[0]
            assert v_discard > v_stale

            real_time = time.time
            with monkeypatch.context() as time_patch:
                time_patch.setattr(oc.time, "time", lambda: real_time() + oc._TOMBSTONE_RETENTION_SECONDS + 1.0)
                oc._seed_project_capacity(projection, index)
            assert _occupancy(manager, rid) is None

            stdout, stderr = proc.communicate("resume\n", timeout=30)
            assert proc.returncode == 0, stderr
        finally:
            if proc.poll() is None:
                proc.kill()

    for _ in range(3):
        oc._seed_project_capacity(projection, index)
    assert index.active_counts()[0] == 2
    assert oc.owner_active_count(manager) == 2
    assert _outbox_rows(manager) == []
    assert _occupancy(manager, rid) is None

    # 清理后（occupancy 行已彻底删除）收到迟到的 V4 post-commit stage / settle 重放，也绝不复活。
    with oc._bind_stage_versions({rid: v_stale}):
        stale_intent = oc.stage_capacity_changes(index, None, {rid: (1,)})
    assert stale_intent is None
    assert _occupancy(manager, rid) is None
    with oc._bind_settlement_versions({rid: v_stale}, {}):
        oc.settle_capacity_changes((projection, project, oc._index_generation(index), "stale-tok", {rid: (1,)}))
    assert _occupancy(manager, rid) is None
    assert oc.owner_active_count(manager) == 2

    # 校验 unversioned pre-stage 携带过期 prune_epoch 时被拒绝；新提交的高版本 V_new > floor 仍正常结清。
    with oc._bind_stage_prune_epoch((project, 0)):
        rejected_pre_stage = oc.stage_capacity_changes(index, None, {"late-pre-stage": (1,)})
    assert rejected_pre_stage is None
    assert _occupancy(manager, "late-pre-stage") is None

    fresh = manager.create_run(goal="fresh-after-prune", root_id="root", parent_id="root")
    assert _occupancy(manager, fresh.id) == (1, None)
    assert index.active_counts()[0] == 3
    assert oc.owner_active_count(manager) == 3
