"""Perf-P1 回归测试：消除 .run-index.sqlite3 心跳/进度双写放大、收窄触发器、解嵌套容量投影与条件等待。"""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace

import pytest

from agent_py_agent.agent.concurrency.retry import bind_retry_remaining
from agent_py_agent.agent.gateway_parts import gateway_history_index
from agent_py_agent.agent.gateway_parts.io import locked_file_transition
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import CapabilityRequest, SubAgentTask
from agent_py_agent.agent.subagents.runner_session_liveness import has_fresh_runner_session
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.persistence import run_index
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex


@pytest.fixture(autouse=True)
def _retire_test_sqlite_connections():
    yield
    sqlite_pool.retire_idle_connections(now=float("inf"))


def _active_running_session(run_id: str, session_id: str = "sess-1", attempt_id: str = "att-1") -> dict[str, object]:
    now = time.time()
    return {
        "schema_version": "runner_session_pool.v1",
        "session_id": session_id,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "launch_id": "launch-1",
        "worker_id": "worker-1",
        "worker_pid": 12345,
        "worker_birth_token": "birth-1",
        "process_epoch": "epoch-1",
        "in_process": True,
        "started_at": now - 1.0,
        "heartbeat_at": now,
        "interval_seconds": 5.0,
        "ended_at": 0.0,
        "status": "running",
    }


def test_runner_heartbeat_skips_run_index_writes_until_stop_obligation_changes(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    task = manager.create_run(goal="heartbeat-skip")
    task.status = "RUNNING"
    task.runner_active_attempt_id = "att-1"
    manager.save(task)

    index = manager.persistence.run_index
    write_tx_calls: list[bool] = []
    orig_tracked = index._tracked_transaction

    @contextmanager
    def spy_tracked(*, immediate):
        write_tx_calls.append(immediate)
        with orig_tracked(immediate=immediate) as db:
            yield db

    monkeypatch.setattr(index, "_tracked_transaction", spy_tracked)

    session = _active_running_session(task.id)
    # 首次发布新 runner_session（session_id 变化）允许写入一次；随后连续多拍同会话 running 心跳均不应写 .run-index.sqlite3。
    assert manager.save_runner_session(task.id, session, now=float(session["heartbeat_at"])) is True
    assert write_tx_calls.count(True) == 2  # mark_pending + upsert on session start
    write_tx_calls.clear()

    for step in range(1, 5):
        now = time.time() + step * 5.0
        beat = {**session, "heartbeat_at": now}
        assert manager.save_runner_session(task.id, beat, now=now) is True

    assert write_tx_calls == [], f"steady heartbeats should not write .run-index.sqlite3: {write_tx_calls}"
    loaded = manager.load(task.id)
    assert has_fresh_runner_session(loaded) is True

    # 当任务进入终态且原执行器补记退出回执时，stop_obligations 从 open=1 变为 open=0，必须写入索引。
    manager.mutate(
        task.id,
        lambda t: (
            setattr(t, "status", "DONE"),
            setattr(t, "runner_active_attempt_id", ""),
            setattr(t, "ended_at", time.time() + 20.0),
        ),
    )
    write_tx_calls.clear()
    exit_at = time.time() + 21.0
    ended_session = {**session, "status": "completed", "heartbeat_at": exit_at, "ended_at": exit_at}
    assert manager.persistence.save_runner_session(task.id, ended_session, now=exit_at, verify_exit_identity=True) is True
    assert write_tx_calls.count(True) == 2  # mark_pending + upsert
    with index.committed() as db:
        rows = db.execute(
            "SELECT stop_open, stop_exit_at FROM stop_obligations WHERE run_id=?",
            (task.id,),
        ).fetchall()
        assert rows and all(stop_open == 0 and stop_exit_at >= exit_at for stop_open, stop_exit_at in rows)


def test_tool_progress_saves_skip_run_index_writes_unless_projection_changes(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    task = manager.create_run(goal="tool-progress-skip")
    task.status = "RUNNING"
    manager.save(task)

    index = manager.persistence.run_index
    write_tx_calls: list[bool] = []
    orig_tracked = index._tracked_transaction

    @contextmanager
    def spy_tracked(*, immediate):
        write_tx_calls.append(immediate)
        with orig_tracked(immediate=immediate) as db:
            yield db

    monkeypatch.setattr(index, "_tracked_transaction", spy_tracked)

    for idx in range(5):
        loaded = manager.load(task.id)
        loaded.current_tool = f"tool_{idx}"
        loaded.heartbeat_at = time.time() + idx
        loaded.updated_at = loaded.heartbeat_at
        loaded.last_progress_at = loaded.heartbeat_at
        loaded.last_progress_summary = f"step {idx}"
        loaded.progress = min(0.9, 0.1 * (idx + 1))
        loaded.attributes["recent_tool_trace"] = [{"tool": f"tool_{idx}", "ok": True, "at": loaded.heartbeat_at}]
        manager.save(loaded)

    assert write_tx_calls == [], f"progress-only saves should not write .run-index.sqlite3: {write_tx_calls}"
    with index.committed() as db:
        assert db.execute("SELECT pending FROM runs WHERE run_id=?", (task.id,)).fetchone() == (0,)

    # 一旦状态或 capability_requests 等索引相关字段变化，必须立即更新 .run-index.sqlite3。
    updated = manager.load(task.id)
    updated.capability_requests.append(
        CapabilityRequest(
            id="cap-1",
            from_run_id=task.id,
            problem="need web",
            needed_capability="web",
            status="OPEN",
        )
    )
    manager.save(updated)
    assert write_tx_calls.count(True) == 2
    with index.committed() as db:
        assert db.execute(
            "SELECT 1 FROM membership WHERE run_id=? AND kind='capability'",
            (task.id,),
        ).fetchone() == (1,)


def test_stop_dirty_runs_update_trigger_is_column_restricted_and_upgrades_existing_db(tmp_path):
    index = SubagentRunIndex(tmp_path / "runs")
    task = SubAgentTask(id="run-trig", goal="trig", thought="", plan=[], status="RUNNING")
    index.upsert(task)

    with index.committed() as db:
        trig_sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='stop_dirty_runs_update'",
        ).fetchone()[0]
    assert "UPDATE OF active, audit_epoch, pending ON runs" in trig_sql

    with index.connect(write=True) as db:
        seq_before = index._stop_dirty_seq(db)
        db.execute("UPDATE runs SET updated=? WHERE run_id=?", (999.0, task.id))
        assert index._stop_dirty_seq(db) == seq_before
        assert db.execute("SELECT 1 FROM stop_dirty_runs WHERE run_id=?", (task.id,)).fetchone() is None

    # 模拟存量老库的旧触发器（AFTER UPDATE ON runs），重开时应自动原地升级并保持 schema=4。
    sqlite_pool.retire_idle_connections(now=float("inf"))
    with closing(sqlite3.connect(index.path)) as raw:
        raw.execute("DROP TRIGGER stop_dirty_runs_update")
        raw.execute(
            """CREATE TRIGGER stop_dirty_runs_update
            AFTER UPDATE ON runs
            WHEN NEW.pending = 0
            BEGIN
                UPDATE meta SET value = value + 1 WHERE key = 'stop_dirty_seq';
                INSERT INTO stop_dirty_runs(run_id, dirty_rev)
                VALUES (NEW.run_id, (SELECT value FROM meta WHERE key = 'stop_dirty_seq'))
                ON CONFLICT(run_id) DO UPDATE SET dirty_rev = excluded.dirty_rev;
            END"""
        )
        raw.commit()

    reopened = SubagentRunIndex(tmp_path / "runs")
    with reopened.committed() as db:
        upgraded_sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='stop_dirty_runs_update'",
        ).fetchone()[0]
        assert db.execute("SELECT value FROM meta WHERE key='schema'").fetchone() == (4,)
    assert "UPDATE OF active, audit_epoch, pending ON runs" in upgraded_sql
    assert reopened.stop_readiness()["stop_ready"] is True


def test_capacity_staging_runs_outside_run_index_writer_guard_and_skips_inactive_insert(tmp_path, monkeypatch):
    cap_dir = tmp_path / "capacity"
    index = SubagentRunIndex(tmp_path / "runs", capacity_directory=cap_dir)
    gate = index._pool._write_gate
    staged_calls: list[tuple[dict, int]] = []
    orig_stage = oc.stage_capacity_changes

    def spy_stage(idx, local, changes):
        assert gate.active_writers == 0, "stage_capacity_changes must NOT hold .run-index.sqlite3 writer_guard"
        if local is not None:
            assert not getattr(local, "in_transaction", False)
        staged_calls.append((dict(changes), gate.active_writers))
        return orig_stage(idx, local, changes)

    monkeypatch.setattr(oc, "stage_capacity_changes", spy_stage)

    # 1) 插入已经 DONE (active=0) 的历史记录不应触发 capacity.sqlite3 写事务。
    done_hist = SubAgentTask(id="hist-done", goal="old", thought="", plan=[], status="DONE")
    index.upsert(done_hist)
    assert staged_calls == []

    # 2) 新建 active=1 应先于/脱离 .run-index 事务进行 stage，并在提交后 settle。
    live = SubAgentTask(id="live-1", goal="live", thought="", plan=[], status="RUNNING")
    index.upsert(live)
    assert staged_calls == [({"live-1": (1,)}, 0)]

    # 3) active 1 -> 0 同样脱离 .run-index writer_guard 执行 stage。
    staged_calls.clear()
    index.upsert(replace(live, status="DONE"))
    assert staged_calls == [({"live-1": (0,)}, 0)]


def test_capacity_outbox_version_fencing_blocks_stale_settlement_and_stays_unnested(tmp_path, monkeypatch):
    cap_dir = tmp_path / "capacity"
    index = SubagentRunIndex(tmp_path / "runs", capacity_directory=cap_dir)
    gate = index._pool._write_gate
    projection = oc._capacity_index(cap_dir)

    orig_seed = oc._seed_project_capacity

    def assert_unnested_seed(proj, idx, **kw):
        assert gate.active_writers == 0, "_seed_project_capacity must NOT hold .run-index writer_guard"
        return orig_seed(proj, idx, **kw)

    monkeypatch.setattr(oc, "_seed_project_capacity", assert_unnested_seed)

    live = SubAgentTask(id="fence-1", goal="live", thought="", plan=[], status="RUNNING")
    index.upsert(live)
    index.upsert(replace(live, status="DONE"))
    project = str(index.workspace.resolve())
    with projection.committed() as db:
        row = db.execute(
            "SELECT active, intent, version FROM occupancy WHERE project=? AND run_id=?",
            (project, "fence-1"),
        ).fetchone()
    assert row is not None and row[0] == 0 and row[1] is None and row[2] >= 2
    newer_ver = row[2]

    # 陈旧版本的重放（version < newer_ver）绝不能把已结束的 occupancy 翻回 active=1。
    stale_intent = (projection, project, oc._index_generation(index), "stale-tok", {"fence-1": (1,)})
    with oc._bind_settlement_versions({"fence-1": newer_ver - 1}, {}):
        oc.settle_capacity_changes(stale_intent)

    with projection.committed() as db:
        after = db.execute(
            "SELECT active, intent, version FROM occupancy WHERE project=? AND run_id=?",
            (project, "fence-1"),
        ).fetchone()
    assert after == (0, None, newer_ver)
    oc._seed_project_capacity(projection, index)
    with index.committed() as db:
        assert db.execute("SELECT count(*) FROM capacity_outbox").fetchone() == (0,)


def test_condition_backed_wait_replaces_sleep_polling_and_trims_pre_upsert_selects(tmp_path, monkeypatch):
    # 1) 验证 _tracked_transaction 等待锁释放不调用 time.sleep 轮询。
    index = SubagentRunIndex(tmp_path / "runs")
    entered = threading.Event()
    release = threading.Event()

    def hold_write():
        with index.connect(write=True):
            entered.set()
            release.wait(2.0)

    holder = threading.Thread(target=hold_write, daemon=True)
    holder.start()
    try:
        assert entered.wait(2.0)
        orig_sleep = time.sleep
        monkeypatch.setattr(run_index.time, "sleep", lambda *_a, **_kw: pytest.fail("time.sleep polling should not run"))

        def release_soon():
            orig_sleep(0.03)
            release.set()

        releaser = threading.Thread(target=release_soon, daemon=True)
        releaser.start()
        deadline = time.monotonic() + 1.0
        with bind_retry_remaining(lambda: max(0.0, deadline - time.monotonic())):
            with index.connect(write=True) as db:
                assert db.in_transaction
        releaser.join(2.0)
    finally:
        release.set()
        holder.join(2.0)

    # 2) 验证 _write_projection 消除了 stop_obligations / system_names / reusable 的冗余预查 SELECT。
    task = SubAgentTask(
        id="run-sql",
        goal="sql",
        thought="",
        plan=[],
        status="RUNNING",
        parent_id="parent",
        root_id="root",
        agent_name="agent-d1-worker-1",
    )
    statements: list[str] = []
    with index.connect(write=True) as db:
        db.set_trace_callback(statements.append)
        try:
            index.upsert(task, connection=db)
        finally:
            db.set_trace_callback(None)
    lowered = [stmt.strip().lower() for stmt in statements]
    assert not any("select" in stmt and "from stop_obligations" in stmt for stmt in lowered)
    assert not any("select" in stmt and "from system_names" in stmt for stmt in lowered)
    assert not any("select" in stmt and "from reusable" in stmt for stmt in lowered)

    # 3) 验证 GatewayHistoryIndex._writer_connection 等待锁释放不调用 time.sleep 轮询。
    paths = gateway_paths_from_root(tmp_path / "gw")
    for folder in (paths.root, paths.inbox, paths.processing, paths.responses, paths.terminal, paths.failed):
        folder.mkdir(parents=True, exist_ok=True)
    hist = gateway_history_index.GatewayHistoryIndex(paths)
    hist.transition.parent.mkdir(parents=True, exist_ok=True)
    h_entered = threading.Event()
    h_release = threading.Event()

    def hold_transition():
        with locked_file_transition(hist.transition):
            h_entered.set()
            h_release.wait(2.0)

    h_holder = threading.Thread(target=hold_transition, daemon=True)
    h_holder.start()
    try:
        assert h_entered.wait(2.0)
        monkeypatch.setattr(
            gateway_history_index.time,
            "sleep",
            lambda *_a, **_kw: pytest.fail("gateway_history_index time.sleep polling should not run"),
        )

        def release_hist_soon():
            orig_sleep(0.03)
            h_release.set()

        h_releaser = threading.Thread(target=release_hist_soon, daemon=True)
        h_releaser.start()
        assert hist.append({"id": "req-no-poll", "status": "completed"}, deadline=time.monotonic() + 1.0) is True
        h_releaser.join(2.0)
    finally:
        h_release.set()
        h_holder.join(2.0)
