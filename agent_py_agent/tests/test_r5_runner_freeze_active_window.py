"""R5-F02 回归：按未结执行责任冻结子代理，年积历史不耗尽 512 冻结上限且不丢物理/窗口/旧库/超额证明。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)
from agent_py_agent.agent.common import capacity_profile, subprocess_admission
from agent_py_agent.agent.concurrency.interrupt import register_interruptible
from agent_py_agent.agent.conversation.authority import CONVERSATION_REQUEST_ID_ATTR
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.control_operation_service import (
    _stop_convergence_state,
    drain_stop_obligations,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.schema import park_runtime_connections
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndex,
    SubagentRunIndexUnavailable,
)
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot
from agent_py_agent.tests.test_r3_stop_runner_proofs import (
    _bind_root,
    _hold_pending_write,
    _queued_child,
    _settle_root,
)
from agent_py_agent.tests.test_r3_stop_runner_proofs import (
    _isolated_cleanup_tracking as _isolated_cleanup_tracking,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _receipt_path,
    _request,
    _stop,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


@pytest.fixture(autouse=True)
def _retire_test_sqlite_connections():
    yield
    sqlite_pool.retire_idle_connections(now=float("inf"))


def _ended_task(
    workspace,
    run_id: str,
    root_id: str,
    *,
    started_at: float = 100.0,
    ended_at: float = 110.0,
    request_key: str = "",
) -> SubAgentTask:
    attrs = {
        "runner_session": {
            "schema_version": "runner_session_pool.v1",
            "run_id": run_id,
            "attempt_id": f"att-{run_id}",
            "session_id": f"sess-{run_id}",
            "status": "completed",
            "started_at": started_at,
            "ended_at": ended_at,
            "heartbeat_at": ended_at,
            "worker_pid": 1,
            "in_process": True,
        },
    }
    if request_key:
        attrs[CONVERSATION_REQUEST_ID_ATTR] = request_key
    return SubAgentTask(
        id=run_id,
        goal="historical done",
        thought="",
        plan=[],
        status="DONE",
        root_id=root_id,
        parent_id=root_id,
        created_at=started_at,
        updated_at=ended_at,
        ended_at=ended_at,
        runner_last_attempt_at=started_at,
        runner_active_attempt_id="",
        attributes=attrs,
        task_workspace_dir=str(workspace),
        agent_run_workspace_dir=str(workspace / "agents" / run_id),
    )


def _sync_seeded_stop_dirty_state(db, run_ids: list[str]) -> None:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_dirty_runs'").fetchone() is None:
        return
    for start in range(0, len(run_ids), 400):
        chunk = run_ids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        db.execute(f"DELETE FROM stop_dirty_runs WHERE run_id IN ({marks})", chunk)
    if (
        db.execute("SELECT value FROM meta WHERE key='stop_index_ready'").fetchone() == (1,)
        and db.execute("SELECT 1 FROM stop_dirty_runs LIMIT 1").fetchone() is None
        and db.execute("SELECT 1 FROM stop_index_backfill WHERE id=1").fetchone() is None
    ):
        seq_row = db.execute("SELECT value FROM meta WHERE key='stop_dirty_seq'").fetchone()
        if seq_row is not None:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_projection_revision', ?)", (seq_row[0],))


def _bulk_seed_exited_runs_in_index(
    index: SubagentRunIndex,
    *,
    root_id: str,
    count: int,
    prefix: str = "hist",
    ended_at: float = 100.0,
    request_key: str = "",
) -> None:
    """直接批量向 run_index 写入真实已退出历史行，验证 513/10,000 级历史下 O(active) 性能。"""
    with index.connect(write=True) as db:
        runs_rows = []
        member_rows = []
        stop_rows = []
        lookup_rows = []
        seeded_ids = []
        has_stop_table = (
            db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_obligations'").fetchone()
            is not None
        )
        for i in range(count):
            run_id = f"{prefix}-{i:05d}"
            seeded_ids.append(run_id)
            runs_rows.append((run_id, 0, 0, ended_at, 0))
            member_rows.append((root_id, "lineage", run_id))
            member_rows.append((run_id, "lineage", run_id))
            member_rows.append(("DONE", "status", run_id))
            member_rows.append(("", "thread", run_id))
            if request_key:
                member_rows.append((request_key, "request", run_id))
            if has_stop_table:
                stop_rows.append((root_id, "lineage", run_id, 0, ended_at))
                stop_rows.append((run_id, "lineage", run_id, 0, ended_at))
                if request_key:
                    stop_rows.append((request_key, "request", run_id, 0, ended_at))
            lookup_rows.append((run_id, root_id, 0))
        db.executemany("INSERT INTO runs(run_id,active,audit_epoch,updated,pending) VALUES (?,?,?,?,?)", runs_rows)
        db.executemany("INSERT OR IGNORE INTO membership(scope_id,kind,run_id) VALUES (?,?,?)", member_rows)
        db.executemany("INSERT INTO run_lookup(run_id,parent_id,cover_open) VALUES (?,?,?)", lookup_rows)
        if has_stop_table:
            db.executemany(
                "INSERT OR IGNORE INTO stop_obligations(scope_id,kind,run_id,stop_open,stop_exit_at) VALUES (?,?,?,?,?)",
                stop_rows,
            )
            _sync_seeded_stop_dirty_state(db, seeded_ids)


@pytest.mark.parametrize("historical_count", [512, 513])
def test_512_and_513_exited_historical_subagents_both_certify_four_proofs(hot, monkeypatch, historical_count):
    """F02 精确边界：512 与 513 条正常退出的历史子代理均不耗尽冻结名额，整树四证全真。"""
    manager = hot.agent.subagents
    _bind_root(hot, "task")
    _bulk_seed_exited_runs_in_index(manager.persistence.run_index, root_id="task", count=historical_count, ended_at=50.0)

    canonical_reads = []
    orig_load = manager.list_runs_by_ids_report

    def track_reads(ids):
        canonical_reads.extend(ids)
        return orig_load(ids)

    monkeypatch.setattr(manager, "list_runs_by_ids_report", track_reads)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] is True, manifest
    assert manifest["runner_refs"] == []
    assert "runner_freeze" not in manifest.get("fence_errors", {})
    assert not manifest.get("pending_runner_freeze")
    assert canonical_reads == []

    manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
    _settle_root(hot)
    stop_convergence.validate_stop_manifest(manifest)
    proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert proof["converged"] is True
    assert proof["proofs"] == _ALL_PROVEN
    assert _stop_convergence_state(manifest, proof) == "completed"


def test_ten_thousand_exited_historical_plus_one_active_freezes_o_active(hot, monkeypatch):
    """10,000 条已退出历史子代理 + 1 条活跃子代理：查询走部分索引，只读 1 条正文，整树四证闭环。"""
    manager = hot.agent.subagents
    index = manager.persistence.run_index
    _bind_root(hot, "task")
    _bulk_seed_exited_runs_in_index(index, root_id="task", count=10_000, ended_at=100.0)

    # 验证查询计划走 stop_obligations_open 部分索引，不扫描 10,000 条历史。
    with index.committed() as db:
        plan_rows = db.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT s.run_id FROM stop_obligations s INDEXED BY stop_obligations_open "
            "JOIN runs r ON r.run_id = s.run_id "
            "WHERE s.scope_id = ? AND s.kind = ? AND s.stop_open = 1",
            ("task", "lineage"),
        ).fetchall()
    plan_text = " ".join(str(row) for row in plan_rows)
    assert "stop_obligations_open" in plan_text, plan_text

    child = manager.create_run(goal="唯一活跃子代理", parent_id="task", root_id="task", depth=1, role="worker")
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id

    canonical_reads = []
    orig_load = manager.list_runs_by_ids_report

    def track_reads(ids):
        canonical_reads.extend(ids)
        return orig_load(ids)

    monkeypatch.setattr(manager, "list_runs_by_ids_report", track_reads)

    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
        manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
        assert manifest["complete"] is True, manifest
        assert manifest["runner_refs"] == [["task", child.id, attempt, session["session_id"]]]
        assert canonical_reads == [child.id]

        manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
        assert not hot.agent.prepare_request_subagent_stop("task", reason="conversation_user_stop").unconfirmed
        _settle_root(hot)
        live = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
        assert live["proofs"]["physical_exit"] is False
        assert live["proofs"]["capacity_released"] is False

    settled = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
    assert settled["converged"] is True
    assert settled["proofs"] == _ALL_PROVEN
    assert _stop_convergence_state(manifest, settled) == "completed"


@pytest.mark.parametrize("hold_kind", ["slot", "interrupt"])
def test_terminal_subagent_holding_host_slot_or_interrupt_stays_frozen(hot, monkeypatch, hold_kind):
    """业务状态与 runner_session 均已终态，但宿主仍占槽或仍挂中断名时，必须被选入冻结清单并阻塞四证直到释放。"""
    manager = hot.agent.subagents
    _bind_root(hot, "task")
    _bulk_seed_exited_runs_in_index(manager.persistence.run_index, root_id="task", count=600, ended_at=50.0)

    child = manager.create_run(goal="终态仍持物理资源", parent_id="task", root_id="task", depth=1, role="worker")
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
        pass
    # 把任务业务状态收为 DONE 且 runner_active_attempt_id 清空，使其在索引中成为 stop_open=0。
    def finish_task(task):
        task.status = "DONE"
        task.runner_active_attempt_id = ""
        task.ended_at = 200.0
        task.attributes["runner_session"]["started_at"] = 190.0
        task.attributes["runner_session"]["ended_at"] = 200.0

    manager.mutate(child.id, finish_task)
    # 确认索引中该子代理确已退休（stop_open=0），但宿主仍持有物理槽/中断。
    with manager.persistence.run_index.committed() as db:
        row = db.execute(
            "SELECT stop_open FROM stop_obligations WHERE run_id=? AND scope_id='task' AND kind='lineage'",
            (child.id,),
        ).fetchone()
    assert row == (0,)

    if hold_kind == "slot":
        gate = subprocess_admission.SubprocessAdmissionGate(capacity=2)
        monkeypatch.setattr(subprocess_admission, "_runner_gate", gate)
        with capacity_profile.gateway_hosted_scope():
            slot = gate.acquire("owner", kind="runner", timeout_seconds=2)
        gate.bind_runner_attempt(slot, child.id, attempt)
        gate.release(slot, exit_confirmed=False)
        try:
            manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
            assert manifest["complete"] is True
            assert ["task", child.id, attempt, session["session_id"]] in manifest["runner_refs"]
            manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
            _settle_root(hot)
            held_proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
            assert held_proof["proofs"]["physical_exit"] is False
            assert held_proof["proofs"]["capacity_released"] is False
            gate.confirm_late_exit(slot)
            done_proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
            assert done_proof["proofs"] == _ALL_PROVEN
        finally:
            gate.confirm_late_exit(slot)
    else:
        token_name = f"subagent-runner-attempt:{child.id}:{attempt}"
        with register_interruptible(token_name):
            manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
            assert manifest["complete"] is True
            assert ["task", child.id, attempt, session["session_id"]] in manifest["runner_refs"]
            manifest["acted"] = {"requests": [], "roots": ["task"], "turns": [], "processes": []}
            _settle_root(hot)
            held_proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
            assert held_proof["proofs"]["physical_exit"] is False
            assert held_proof["proofs"]["capacity_released"] is False
        done_proof = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
        assert done_proof["proofs"] == _ALL_PROVEN


def test_window_overlap_exit_selected_among_historical_and_successor_excluded(gateway, monkeypatch):
    """600 条旧历史 + 1 条在冻结窗内退出的原代 + 1 条窗口后新建的后继代：仅冻结窗口内原代，不扫旧历史、不冻结后继。"""
    agent, paths, _ = gateway
    _, child = _queued_child(gateway)
    manager = agent.subagents
    _bulk_seed_exited_runs_in_index(manager.persistence.run_index, root_id="request", count=600, ended_at=50.0)
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id

    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
        with _hold_pending_write(manager, child, monkeypatch):
            code, body = _stop(gateway, "f02-window-overlap")
            assert code == 202 and body["control_state"] == "stop_convergence_pending", body
            op = body["operation_id"]
            receipt_path = _receipt_path(gateway, op)
            initial = read_json_file(receipt_path)["stop_manifest"]
            assert initial["pending_runner_freeze"] is True and initial["complete"] is True

    # 原代已退出且业务状态进入 DONE（stop_open=0，但 stop_exit_at >= stop_started_at）。
    manager.mutate(child.id, lambda t: setattr(t, "status", "DONE"))
    # 窗口之后新建的后继代不得被冻结。
    successor = manager.create_run(goal="后继代", parent_id="request", root_id="request", depth=1, role="worker")
    succ_attempt = manager.lifecycle.prepare_runner_attempt(successor.id).runner_active_attempt_id

    canonical_reads = []
    orig_load = manager.list_runs_by_ids_report

    def track_reads(ids):
        canonical_reads.extend(ids)
        return orig_load(ids)

    monkeypatch.setattr(manager, "list_runs_by_ids_report", track_reads)
    with runner_session_lease(RunnerSessionPoolLease(manager, successor.id, attempt_id=succ_attempt)):
        drain_stop_obligations(agent, paths)
    sealed = read_json_file(receipt_path)["stop_manifest"]
    assert sealed["complete"] is True and not sealed.get("pending_runner_freeze")
    assert ["request", child.id, attempt, session["session_id"]] in sealed["runner_refs"]
    assert all(ref[1] != successor.id for ref in sealed["runner_refs"])
    # 绝不读取 600 条旧历史正文。
    assert len(canonical_reads) <= 2 and child.id in canonical_reads
    code, status = _request(gateway, "GET", f"/control-status/{op}")
    assert code == 200 and status["control_state"] == "completed"


def test_multi_root_alias_deduplicates_budget_and_true_overflow_fails_closed(hot, monkeypatch):
    """同一子代理被 request 与 task 两个根同时命中只计 1 个名额且保留双根归属；真正超额时失败关闭。"""
    monkeypatch.setattr(stop_convergence, "_STOP_MANIFEST_TARGET_LIMIT_RECORDS", 4)
    manager = hot.agent.subagents
    _bind_root(hot, "root-task")
    _bind_root(hot, "root-req")

    # 4 个活跃子代理同时归属 root-task (root_id/parent_id) 和 root-req (conversation_request_id)。
    shared_children = []
    for idx in range(4):
        child = manager.create_run(
            goal=f"双根共享子代理 {idx}",
            parent_id="root-task",
            root_id="root-task",
            depth=1,
            role="worker",
            attributes={CONVERSATION_REQUEST_ID_ATTR: "root-req"},
        )
        shared_children.append(child)

    # 再加 200 条已退出历史子代理验证历史不占名额。
    _bulk_seed_exited_runs_in_index(
        manager.persistence.run_index, root_id="root-task", request_key="root-req", count=200, ended_at=10.0,
    )

    # 先验证直接调用 stop_candidate_ids：4 个唯一身份 <= limit=4 且双根均保留归属。
    selection = manager.persistence.run_index.stop_candidate_ids(
        {
            "root-task": ({"root-task"}, "root-task", 0),
            "root-req": ({"root-req"}, "root-req", 0),
        },
        window=None,
        limit=4,
    )
    assert selection.complete is True
    assert len(selection.unique_run_ids) == 4
    expected_ids = tuple(sorted(c.id for c in shared_children))
    assert selection.by_root["root-task"] == expected_ids
    assert selection.by_root["root-req"] == expected_ids

    # 通过完整 freeze_stop_manifest 验证：只读 4 次正文（缓存复用）且 complete=True！
    reads = []
    orig_load = manager.list_runs_by_ids_report

    def track_reads(ids):
        reads.extend(ids)
        return orig_load(ids)

    monkeypatch.setattr(manager, "list_runs_by_ids_report", track_reads)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] is True, manifest
    assert len(reads) == 4 and set(reads) == set(expected_ids)

    # 新增第 5 个真正活跃的子代理 -> 真正超额（5 > 4），必须失败关闭，不得截断报完成！
    manager.create_run(goal="第 5 个超额活跃子代理", parent_id="root-task", root_id="root-task", depth=1, role="worker")
    with pytest.raises(SubagentRunIndexUnavailable):
        manager.persistence.run_index.stop_candidate_ids(
            {"root-task": ({"root-task"}, "root-task", 0), "root-req": ({"root-req"}, "root-req", 0)},
            window=None,
            limit=4,
        )
    overflow_manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert overflow_manifest["complete"] is False
    assert "runner_freeze" in overflow_manifest.get("fence_errors", {})


def test_legacy_schema_4_db_reports_pending_until_bounded_cursor_backfill_completes(tmp_path, monkeypatch):
    """旧 schema=4 索引库缺少 stop_obligations 覆盖时拒绝报空，按有界游标分片回填（含冷重启续扫）后恢复。"""
    from agent_py_agent.agent.subagents.manager import SubAgentManager
    from agent_py_agent.agent.subagents.services.persistence.service import (
        SubAgentPersistenceService,
    )

    workspace = tmp_path / "runs"
    manager = SubAgentManager(workspace, workspace_root=tmp_path)
    # 建 20 条真实已退出历史 + 1 条真实活跃子代理。
    ended_ids = []
    for idx in range(20):
        task = manager.create_run(goal=f"legacy-done-{idx}", parent_id="root-legacy", root_id="root-legacy", depth=1)
        attempt = manager.lifecycle.prepare_runner_attempt(task.id).runner_active_attempt_id
        with runner_session_lease(RunnerSessionPoolLease(manager, task.id, attempt_id=attempt)):
            pass
        manager.mutate(task.id, lambda t: (setattr(t, "status", "DONE"), setattr(t, "runner_active_attempt_id", "")))
        ended_ids.append(task.id)
    live = manager.create_run(goal="legacy-active", parent_id="root-legacy", root_id="root-legacy", depth=1)

    # 模拟升级前的旧 schema=4 数据库：删除 stop_obligations/stop_index_backfill 与 stop_index_ready 键。
    db_path = manager.persistence.run_index.path
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("DROP TABLE IF EXISTS stop_obligations")
        raw.execute("DROP TABLE IF EXISTS stop_index_backfill")
        raw.execute("DELETE FROM meta WHERE key='stop_index_ready'")
        raw.commit()

    # 暂停后台维护线程，冷重启重新打开索引以手动驱动有界游标分片。
    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    reopened = SubAgentManager(workspace, workspace_root=tmp_path)
    index = reopened.persistence.run_index
    # 普通非停止就绪度保持完全兼容。
    assert index.readiness() == {"complete": True, "pending": False}
    assert index.stop_readiness()["stop_ready"] is False

    # 覆盖未建完前绝不报空，返回可诊断的 stop_backfill_pending=True。
    with pytest.raises(SubagentRunIndexUnavailable) as err:
        index.stop_candidate_ids({"root-legacy": ({"root-legacy"}, "root-legacy", None)}, window=None, limit=512)
    assert err.value.stop_backfill_pending is True

    # 第一批有界回填（batch_size=8）：进度落盘，尚未完成。
    step1 = index.backfill_stop_obligations(reopened.persistence.load, batch_size=8)
    assert step1["processed"] == 8 and step1["stop_ready"] is False and step1["cursor"]

    # 模拟进程冷重启后从持久化游标继续回填，不从头重扫。
    restarted = SubAgentManager(workspace, workspace_root=tmp_path)
    index2 = restarted.persistence.run_index
    step2 = index2.backfill_stop_obligations(restarted.persistence.load, batch_size=8)
    assert step2["processed"] == 8 and step2["cursor"] > step1["cursor"] and step2["stop_ready"] is False

    step3 = index2.backfill_stop_obligations(restarted.persistence.load, batch_size=8)
    assert step3["stop_ready"] is True and step3["errors"] == []

    # 回填完成后精确只选出 1 条活跃子代理，20 条历史全部退休。
    result = index2.stop_candidate_ids({"root-legacy": ({"root-legacy"}, "root-legacy", None)}, window=None, limit=512)
    assert result.complete is True
    assert result.unique_run_ids == (live.id,)
    assert result.by_root["root-legacy"] == (live.id,)

    # 同时验证历史读口 request_ids 仍保留完整 21 条历史语义。
    assert len(index2.request_ids({"root-legacy"}, "root-legacy", None)) == 21


def test_historical_subagent_runs_for_request_unchanged(hot):
    """常规历史查询 SimpleAgent.subagent_runs_for_request 仍返回全部已结束的历史子代理。"""
    manager = hot.agent.subagents
    child = manager.create_run(goal="历史任务", parent_id="hist-root", root_id="hist-root", depth=1, role="worker")
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)):
        pass
    manager.mutate(child.id, lambda t: (setattr(t, "status", "DONE"), setattr(t, "runner_active_attempt_id", "")))
    assert [t.id for t in hot.agent.subagent_runs_for_request("hist-root")] == [child.id]


def test_unpublished_started_attempt_selected_among_historical_subagents(hot, monkeypatch):
    """600 条已退出历史子代理 + 1 条尚无 runner_session 的已激活尝试：精确冻结该未发表尝试且不扫历史。"""
    manager = hot.agent.subagents
    _bind_root(hot, "task")
    _bulk_seed_exited_runs_in_index(manager.persistence.run_index, root_id="task", count=600, ended_at=50.0)

    child = manager.create_run(goal="尚无会话的已激活尝试", parent_id="task", root_id="task", depth=1, role="worker")
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id

    canonical_reads = []
    orig_load = manager.list_runs_by_ids_report

    def track_reads(ids):
        canonical_reads.extend(ids)
        return orig_load(ids)

    monkeypatch.setattr(manager, "list_runs_by_ids_report", track_reads)
    manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
    assert manifest["complete"] is True, manifest
    assert manifest["runner_refs"] == [["task", child.id, attempt, ""]]
    assert canonical_reads == [child.id]


def test_sixty_roots_with_thirty_thousand_unrelated_host_slots_freezes_bounded(hot, monkeypatch):
    """ASTRA-A04 回归：60 根 + 30,000 个无关活跃占槽 + 1 个跨根终态占槽目标，必须有界批查询且亚秒收口。"""
    manager = hot.agent.subagents
    index = manager.persistence.run_index
    # 在同一索引内写入 30,000 条合法但仅属于其它根的活跃成员。
    foreign_ids = [f"foreign-{i:05d}" for i in range(30_000)]
    with index.connect(write=True) as db:
        db.executemany(
            "INSERT INTO runs(run_id,active,audit_epoch,updated,pending) VALUES (?,?,?,?,?)",
            [(rid, 1, 0, 100.0, 0) for rid in foreign_ids],
        )
        mems = []
        stops = []
        for i, rid in enumerate(foreign_ids):
            froot = f"other-root-{i % 100:03d}"
            mems.append((froot, "lineage", rid))
            mems.append((rid, "lineage", rid))
            mems.append(("RUNNING", "status", rid))
            mems.append(("", "thread", rid))
            stops.append((froot, "lineage", rid, 1, 0.0))
            stops.append((rid, "lineage", rid, 1, 0.0))
        db.executemany("INSERT OR IGNORE INTO membership(scope_id,kind,run_id) VALUES (?,?,?)", mems)
        db.executemany(
            "INSERT OR IGNORE INTO stop_obligations(scope_id,kind,run_id,stop_open,stop_exit_at) VALUES (?,?,?,?,?)",
            stops,
        )
        _sync_seeded_stop_dirty_state(db, foreign_ids)

    # 在当前会话绑定 60 个目标根（其中 target-root-40 为活动命名 Audit run_epoch=2，验证全链纪元排除）。
    target_roots = [f"target-root-{i:02d}" for i in range(60)]
    for root in target_roots:
        if root == "target-root-40":
            hot.agent.conversation_store.tasks.bind({
                "task_id": root,
                "thread_id": hot.scope.thread_id,
                "status": "active",
                "work_kind": "audit",
                "run_epoch": 2,
            })
        else:
            _bind_root(hot, root)

    # 构造 1 个跨 target-root-30 (lineage) 与 target-root-31 (request) 的终态子代理，
    # 业务状态已 DONE 且会话已退出（stop_open=0），仅因仍占宿主物理槽而必须被冻结。
    child = manager.create_run(
        goal="跨根终态占槽目标",
        parent_id="target-root-30",
        root_id="target-root-30",
        depth=1,
        role="worker",
        attributes={CONVERSATION_REQUEST_ID_ATTR: "target-root-31"},
    )
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    with runner_session_lease(RunnerSessionPoolLease(manager, child.id, attempt_id=attempt)) as session:
        pass

    def finish_child(task):
        task.status = "DONE"
        task.runner_active_attempt_id = ""
        task.ended_at = 200.0
        task.attributes["runner_session"]["started_at"] = 190.0
        task.attributes["runner_session"]["ended_at"] = 200.0

    manager.mutate(child.id, finish_child)

    # 另建 1 个不同 audit_epoch 的终态子代理验证批查询不跨纪元误选。
    wrong_epoch = manager.create_run(
        goal="旧纪元终态子代理",
        parent_id="target-root-40",
        root_id="target-root-40",
        depth=1,
        role="worker",
        attributes={"audit_run_epoch": 1},
    )
    manager.mutate(
        wrong_epoch.id,
        lambda t: (setattr(t, "status", "DONE"), setattr(t, "runner_active_attempt_id", ""), setattr(t, "ended_at", 120.0)),
    )

    extra_pool = [*foreign_ids, child.id, wrong_epoch.id]
    selections = {
        root: ({root}, root, 2 if root == "target-root-40" else None)
        for root in target_roots
    }

    # 路径 1：小目标历史 + 30k 无关占槽（直接调用 stop_candidate_ids）
    from agent_py_agent.agent.io.sqlite_connection import TrackedSQLiteConnection

    sql_count = [0]
    orig_execute = TrackedSQLiteConnection.execute

    def counting_execute(conn, sql, parameters=()):
        sql_count[0] += 1
        return orig_execute(conn, sql, parameters)

    monkeypatch.setattr(TrackedSQLiteConnection, "execute", counting_execute)

    t0 = time.perf_counter()
    sel = index.stop_candidate_ids(selections, window=None, limit=512, extra_run_ids=extra_pool)
    elapsed_fast = time.perf_counter() - t0

    assert sel.complete is True
    assert sel.unique_run_ids == (child.id,)
    assert sel.by_root["target-root-30"] == (child.id,)
    assert sel.by_root["target-root-31"] == (child.id,)
    assert sel.by_root["target-root-40"] == ()
    assert 0 < sql_count[0] < 50, f"expected bounded fast-path SQL count, got {sql_count[0]}"
    assert elapsed_fast < 1.0, f"expected sub-second fast-path selection, took {elapsed_fast:.3f}s"

    # 路径 2：完整 freeze_stop_manifest + 宿主物理槽 + 释放后四证全真
    gate = subprocess_admission.SubprocessAdmissionGate(capacity=2)
    monkeypatch.setattr(subprocess_admission, "_runner_gate", gate)
    with capacity_profile.gateway_hosted_scope():
        slot = gate.acquire("owner", kind="runner", timeout_seconds=2)
    gate.bind_runner_attempt(slot, child.id, attempt)
    gate.release(slot, exit_confirmed=False)
    monkeypatch.setattr(
        subprocess_admission,
        "occupied_runner_attempt_run_ids",
        lambda: frozenset(foreign_ids) | frozenset({child.id, wrong_epoch.id}),
    )
    canonical_reads = []
    orig_load = manager.list_runs_by_ids_report

    def track_reads(ids):
        canonical_reads.extend(ids)
        return orig_load(ids)

    monkeypatch.setattr(manager, "list_runs_by_ids_report", track_reads)
    try:
        sql_count[0] = 0
        t0 = time.perf_counter()
        with park_runtime_connections():  # 网关的停止请求都在这个范围里跑
            manifest = stop_convergence.freeze_stop_manifest(hot.agent, hot.paths, hot.control_scope)
        elapsed_freeze = time.perf_counter() - t0
        assert manifest["complete"] is True, manifest
        assert ["target-root-30", child.id, attempt, session["session_id"]] in manifest["runner_refs"]
        assert ["target-root-31", child.id, attempt, session["session_id"]] in manifest["runner_refs"]
        assert canonical_reads == [child.id]
        assert 0 < sql_count[0] < 100, f"expected bounded freeze SQL count, got {sql_count[0]}"
        assert elapsed_freeze < 1.0, f"expected sub-second freeze, took {elapsed_freeze:.3f}s"

        manifest["acted"] = {"requests": [], "roots": target_roots, "turns": [], "processes": []}
        for root in target_roots:
            hot.agent.conversation_store.tasks.update_status({"task_id": root, "status": "interrupted"})
        assert hot.repo.settle_agent_run(
            agent_run_id=hot.record["agent_run_id"],
            attempt_id=hot.record["attempt_id"],
            status="cancelled",
        )["settled"]
        held = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
        assert held["proofs"]["physical_exit"] is False
        assert held["proofs"]["capacity_released"] is False
        gate.confirm_late_exit(slot)
        done = stop_convergence.evaluate_stop_proofs(hot.agent, hot.paths, hot.control_scope, manifest)
        assert done["converged"] is True
        assert done["proofs"] == _ALL_PROVEN
    finally:
        gate.confirm_late_exit(slot)

    # 路径 3：大目标历史（600 条旧历史触发回退批查路径）+ 30k 无关占槽，仍必须有界且排除旧纪元。
    _bulk_seed_exited_runs_in_index(index, root_id="target-root-00", count=600, ended_at=40.0)
    sql_count[0] = 0
    t0 = time.perf_counter()
    sel_large = index.stop_candidate_ids(selections, window=None, limit=512, extra_run_ids=extra_pool)
    elapsed_large = time.perf_counter() - t0
    assert sel_large.complete is True
    assert sel_large.unique_run_ids == (child.id,)
    assert sel_large.by_root["target-root-30"] == (child.id,)
    assert sel_large.by_root["target-root-31"] == (child.id,)
    assert sel_large.by_root["target-root-40"] == ()
    assert 0 < sql_count[0] < 200, f"expected bounded chunked SQL count with large history, got {sql_count[0]}"
    assert elapsed_large < 1.0, f"expected sub-second chunked selection with large history, took {elapsed_large:.3f}s"
