"""Perf-P1 回归测试：消除 .run-index.sqlite3 心跳/进度双写放大、收窄触发器、解嵌套容量投影与条件等待。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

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


# LLM: Fable P2-2 locator 抖动：task.json/run.json 只是指向 canonical 的定位记录；同会话稳态心跳与只推进 updated_at 的
#   进度保存不得重写（每次重写都 fsync）任何一份 locator，状态变化仍刷新 status_mirror，列表照样看到最新心跳。
# 函数用途: 验证稳态心跳与进度保存不改写 locator 文件。
def test_steady_heartbeats_and_progress_saves_keep_locators_unchanged(tmp_path):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    task = manager.create_run(goal="locator-stable")
    task.status = "RUNNING"
    task.runner_active_attempt_id = "att-1"
    manager.save(task)
    session = _active_running_session(task.id)
    assert manager.save_runner_session(task.id, session, now=float(session["heartbeat_at"])) is True
    loaded = manager.load(task.id)
    locators = list(dict.fromkeys([
        manager.workspace / task.id / "task.json", manager.workspace / task.id / "run.json",
        Path(loaded.task_dir) / "task.json", Path(loaded.task_dir) / "run.json",
    ]))
    before = {path: (path.stat().st_ino, path.read_bytes()) for path in locators}
    now = time.time()
    for step in range(1, 4):
        now = time.time() + step * 5.0
        assert manager.save_runner_session(task.id, {**session, "heartbeat_at": now}, now=now) is True
    progressed = manager.load(task.id)
    progressed.updated_at = now + 1.0
    manager.save(progressed)
    assert {path: (path.stat().st_ino, path.read_bytes()) for path in locators} == before
    listed = [run for run in manager.persistence.list_runs_report().runs if run.id == task.id]
    assert listed and listed[0].heartbeat_at >= now - 0.001

    blocked = manager.load(task.id)
    blocked.status = "BLOCKED"
    manager.save(blocked)
    assert all(json.loads(path.read_text(encoding="utf-8"))["status_mirror"] == "BLOCKED" for path in locators)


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


def test_backfill_stop_obligations_skips_missing_historical_files_and_unchanged_rows(tmp_path, monkeypatch):
    """缺 canonical_state.json / task.json 的历史记录不卡死 backfill_stop_obligations，且已匹配行零冗余写 WAL。"""
    from pathlib import Path

    from agent_py_agent.agent.subagents.services.agent_run_state import CANONICAL_STATE_FILENAME
    from agent_py_agent.agent.subagents.services.persistence.service import (
        SubAgentPersistenceService,
    )

    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    service = manager.persistence
    index = service.run_index

    runs = []
    for idx in range(5):
        task = manager.create_run(goal=f"hist-{idx}", parent_id="root-bf", root_id="root-bf", depth=1)
        if idx != 4:
            manager.mutate(
                task.id,
                lambda t, i=idx: (
                    setattr(t, "status", "DONE"),
                    setattr(t, "runner_active_attempt_id", ""),
                    setattr(t, "ended_at", 100.0 + i),
                ),
            )
        runs.append(manager.load(task.id))

    # 让第 2 条记录保留 locator task.json 但缺失 canonical_state.json；第 3 条缺失 task.json（并制造一条陈旧 stop_obligations）。
    missing_canonical = runs[1]
    canonical_file = Path(missing_canonical.agent_run_workspace_dir) / CANONICAL_STATE_FILENAME
    if canonical_file.exists():
        canonical_file.unlink()
    else:
        (manager.workspace / missing_canonical.id / "task.json").unlink()
    missing_locator = runs[2]
    (manager.workspace / missing_locator.id / "task.json").unlink()

    with index.connect(write=True) as db:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_index_ready', 0)")
        db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_projection_revision', 0)")
        db.execute("INSERT OR REPLACE INTO stop_index_backfill(id, after_run_id, had_errors) VALUES (1, '', 0)")
        # 故意为已缺失的历史运行留一条陈旧 stop_open=1，验证回填会清理陈旧行而不报错卡死。
        db.execute(
            "INSERT OR REPLACE INTO stop_obligations VALUES ('root-bf', 'lineage', ?, 1, 0.0)",
            (missing_locator.id,),
        )

    sqlite_pool.retire_idle_connections(now=float("inf"))
    reopened = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    reopened_idx = reopened.persistence.run_index

    write_sql_statements: list[str] = []
    orig_connect = reopened_idx.connect

    @contextmanager
    def spy_connect(*, write: bool = False):
        with orig_connect(write=write) as db:
            if write:
                db.set_trace_callback(write_sql_statements.append)
            try:
                yield db
            finally:
                if write:
                    db.set_trace_callback(None)

    monkeypatch.setattr(reopened_idx, "connect", spy_connect)

    cursors: list[str] = []
    steps = 0
    while steps < 10:
        steps += 1
        report = reopened_idx.backfill_stop_obligations(reopened.persistence.load, batch_size=2)
        assert report["errors"] == [], report
        cursors.append(str(report["cursor"]))
        if report["stop_ready"]:
            break
    assert steps <= 4
    assert reopened_idx.stop_readiness()["stop_ready"] is True
    # 游标必须单调推进到收口，不得因 FileNotFoundError 重置回 '' 后重复扫描。
    assert all(a < b for a, b in zip(cursors[:-1], cursors[1:]) if b), cursors

    # 已有匹配 stop_obligations 的运行（runs[0], runs[3], runs[4]）及保留有效 stop_exit_at 的 missing_canonical（runs[1]）
    # 不应触发 DELETE/INSERT stop_obligations 写放大；
    # 唯一允许的 stop_obligations 写是依据 recovered canonical_state 证伪并退休 missing_locator 的陈旧 stop_open=1 行。
    stop_writes = [
        stmt for stmt in write_sql_statements
        if "stop_obligations" in stmt.lower() and stmt.lstrip().lower().startswith(("delete", "insert", "update"))
    ]
    assert len(stop_writes) == 1, stop_writes
    assert missing_locator.id in stop_writes[0], stop_writes[0]
    assert "INSERT INTO stop_obligations" in stop_writes[0], stop_writes[0]
    with reopened_idx.committed() as db:
        assert db.execute(
            "SELECT stop_open, stop_exit_at FROM stop_obligations WHERE run_id=?",
            (missing_canonical.id,),
        ).fetchall() == [(0, 101.0), (0, 101.0)]
        assert db.execute(
            "SELECT stop_open, stop_exit_at FROM stop_obligations WHERE run_id=?",
            (missing_locator.id,),
        ).fetchall() == [(0, 102.0), (0, 102.0)]

    # 就绪后再次调用 prepare_run_index_for_read / backfill_stop_obligations 不得再触发任何写锁。
    write_sql_statements.clear()
    assert reopened_idx.backfill_stop_obligations(reopened.persistence.load, batch_size=2)["stop_ready"] is True
    assert write_sql_statements == []
    sel = reopened_idx.stop_candidate_ids({"root-bf": ({"root-bf"}, "root-bf", None)}, window=None, limit=64)
    assert sel.unique_run_ids == (runs[4].id,)
    sel_freeze = reopened_idx.stop_candidate_ids(
        {"root-bf": ({"root-bf"}, "root-bf", None)},
        window=(100.5, 105.0),
        limit=64,
    )
    assert set(sel_freeze.unique_run_ids) == {missing_canonical.id, missing_locator.id, runs[3].id, runs[4].id}


def test_backfill_stop_obligations_preserves_active_run_missing_locator_and_converges_after_restore(
    tmp_path, monkeypatch,
):
    """F1 回归：仅定位 task.json 缺失但项目行仍活跃时，回填必须保留开放停止责任且不阻断游标，恢复定位后可正常核销。"""
    import json
    from pathlib import Path

    from agent_py_agent.agent.subagents.manager import stop_scope_runs
    from agent_py_agent.agent.subagents.services.agent_run_state import CANONICAL_STATE_FILENAME
    from agent_py_agent.agent.subagents.services.persistence.run_index import (
        SubagentRunIndexUnavailable,
    )
    from agent_py_agent.agent.subagents.services.persistence.service import (
        SubAgentPersistenceService,
    )

    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    service = manager.persistence
    index = service.run_index

    active_missing = manager.create_run(goal="active-missing-locator", root_id="stop-scope", parent_id="stop-scope", depth=1)
    manager.mutate(
        active_missing.id,
        lambda t: (setattr(t, "status", "RUNNING"), setattr(t, "runner_active_attempt_id", "real-active-attempt")),
    )
    active_wiped = manager.create_run(goal="active-wiped-obligations", root_id="stop-scope", parent_id="stop-scope", depth=1)
    manager.mutate(
        active_wiped.id,
        lambda t: (setattr(t, "status", "RUNNING"), setattr(t, "runner_active_attempt_id", "real-active-attempt-2")),
    )
    healthy_active = manager.create_run(goal="healthy-active", root_id="other-scope", parent_id="other-scope", depth=1)
    manager.mutate(
        healthy_active.id,
        lambda t: (setattr(t, "status", "RUNNING"), setattr(t, "runner_active_attempt_id", "healthy-attempt")),
    )
    terminal_missing = manager.create_run(goal="terminal-missing", root_id="stop-scope", parent_id="stop-scope", depth=1)
    manager.mutate(
        terminal_missing.id,
        lambda t: (
            setattr(t, "status", "DONE"),
            setattr(t, "runner_active_attempt_id", ""),
            setattr(t, "ended_at", 200.0),
        ),
    )

    loaded_active = manager.load(active_missing.id)
    locator_path = manager.workspace / active_missing.id / "task.json"
    locator_backup = locator_path.read_text(encoding="utf-8")
    canonical_path = Path(loaded_active.agent_run_workspace_dir) / CANONICAL_STATE_FILENAME
    assert canonical_path.exists() and locator_path.exists() and not canonical_path.samefile(locator_path)

    # 触发 dirty 账本并删掉两个活跃 run 与一个终态历史 run 的 locator，且模拟其中一个活跃 run 的 stop_obligations 被擦除。
    with index.connect(write=True) as db:
        db.execute("DELETE FROM stop_obligations WHERE run_id=?", (active_wiped.id,))
        db.execute(
            "INSERT OR REPLACE INTO stop_obligations VALUES ('stop-scope', 'lineage', ?, 1, 0.0)",
            (terminal_missing.id,),
        )
        db.execute(
            "UPDATE runs SET active=active WHERE run_id IN (?,?,?,?)",
            (active_missing.id, active_wiped.id, healthy_active.id, terminal_missing.id),
        )
    locator_path.unlink()
    (manager.workspace / active_wiped.id / "task.json").unlink()
    (manager.workspace / terminal_missing.id / "task.json").unlink()

    reports = []
    for _ in range(5):
        report = index.backfill_stop_obligations(service.load, batch_size=2)
        reports.append(report)
        if report["stop_ready"]:
            break
    assert reports[-1]["stop_ready"] is True
    assert all(r["errors"] == [] for r in reports)

    with index.committed() as db:
        assert db.execute(
            "SELECT stop_open FROM stop_obligations WHERE run_id=?", (active_missing.id,),
        ).fetchall() == [(1,), (1,)]
        assert db.execute(
            "SELECT stop_open FROM stop_obligations WHERE run_id=?", (active_wiped.id,),
        ).fetchall() == [(1,), (1,)]
        assert db.execute(
            "SELECT stop_open, stop_exit_at FROM stop_obligations WHERE run_id=?", (terminal_missing.id,),
        ).fetchall() == [(0, 200.0), (0, 200.0)]

    sel = index.stop_candidate_ids({"stop-scope": ({"stop-scope"}, "stop-scope", None)}, window=None, limit=64)
    assert sel.complete is True
    assert set(sel.unique_run_ids) == {active_missing.id, active_wiped.id}

    # 健康无关根同样不受阻塞。
    other_sel = index.stop_candidate_ids({"other-scope": ({"other-scope"}, "other-scope", None)}, window=None, limit=64)
    assert other_sel.complete is True and other_sel.unique_run_ids == (healthy_active.id,)

    # 生产选择入口必须 fail-closed（绝不能把缺失定位的活跃 run 吞成空列表）。
    with pytest.raises(SubagentRunIndexUnavailable):
        stop_scope_runs(manager, {"stop-scope"}, "stop-scope", None, window=None, limit=64)

    # 恢复定位文件后：可正常加载；一旦任务终态退出，即可彻底核销停止责任。
    locator_path.write_text(locator_backup, encoding="utf-8")
    assert json.loads(canonical_path.read_text(encoding="utf-8"))["status"] == "RUNNING"
    manager.mutate(
        active_missing.id,
        lambda t: (setattr(t, "status", "DONE"), setattr(t, "runner_active_attempt_id", ""), setattr(t, "ended_at", 300.0)),
    )
    with index.committed() as db:
        assert db.execute(
            "SELECT stop_open FROM stop_obligations WHERE run_id=?", (active_missing.id,),
        ).fetchall() == [(0,), (0,)]
    sel_after = index.stop_candidate_ids({"stop-scope": ({"stop-scope"}, "stop-scope", None)}, window=None, limit=64)
    assert sel_after.unique_run_ids == (active_wiped.id,)


@pytest.mark.parametrize("mode", ["open", "freeze"])
@pytest.mark.parametrize("drop_canonical", [False, True])
def test_backfill_stop_obligations_preserves_logical_done_open_and_freeze_exit_and_converges_after_restore(
    tmp_path, monkeypatch, mode: str, drop_canonical: bool,
):
    """F1 复审回归：逻辑 DONE 仍有活跃 attempt 或已退出且 stop_exit_at 落入冻结窗时，缺 locator 不得删责或清退出水位，恢复定位后公开入口须重新选中。"""
    from pathlib import Path

    from agent_py_agent.agent.subagents.manager import stop_scope_runs
    from agent_py_agent.agent.subagents.services.agent_run_state import CANONICAL_STATE_FILENAME
    from agent_py_agent.agent.subagents.services.persistence.run_index import (
        SubagentRunIndexUnavailable,
    )
    from agent_py_agent.agent.subagents.services.persistence.service import (
        SubAgentPersistenceService,
    )

    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    service = manager.persistence
    index = service.run_index

    run = manager.create_run(goal=f"done-{mode}", root_id="stop-scope", parent_id="stop-scope", depth=1)
    manager.mutate(
        run.id,
        lambda t: (setattr(t, "status", "RUNNING"), setattr(t, "runner_active_attempt_id", "real-active-attempt")),
    )
    window = (time.time() - 1.0, time.time() + 60.0) if mode == "freeze" else None
    if mode == "freeze":
        manager.mutate(run.id, lambda t: setattr(t, "runner_active_attempt_id", ""))
    manager.lifecycle.set_status(run.id, "DONE")

    other = manager.create_run(goal="other-healthy", root_id="other-scope", parent_id="other-scope", depth=1)
    manager.mutate(other.id, lambda t: setattr(t, "status", "RUNNING"))

    active = manager.load(run.id)
    assert active.status == "DONE"
    selectors = {"stop-scope": ({"stop-scope"}, "stop-scope", None)}
    baseline_public = [t.id for t in stop_scope_runs(manager, {"stop-scope"}, "stop-scope", None, window=window, limit=64)]
    assert run.id in baseline_public

    locator = manager.workspace / run.id / "task.json"
    mirror = manager.workspace / run.id / "run.json"
    canonical = Path(active.agent_run_workspace_dir) / CANONICAL_STATE_FILENAME
    assert canonical.exists() and locator.exists() and not canonical.samefile(locator)
    original_locator = locator.read_bytes()
    original_canonical = canonical.read_bytes()

    with index.connect(write=True) as db:
        db.execute("UPDATE runs SET active=active WHERE run_id=?", (run.id,))
    locator.unlink()
    if drop_canonical:
        if mirror.exists():
            mirror.unlink()
        canonical.unlink()

    steps = [index.backfill_stop_obligations(service.load, batch_size=64) for _ in range(2)]
    assert steps[-1]["stop_ready"] is True
    assert all(step["errors"] == [] for step in steps)

    with index.committed() as db:
        assert db.execute("SELECT active, pending FROM runs WHERE run_id=?", (run.id,)).fetchone() == (0, 0)
        proofs = db.execute(
            "SELECT kind, stop_open, stop_exit_at FROM stop_obligations WHERE run_id=? ORDER BY kind",
            (run.id,),
        ).fetchall()
    if mode == "open":
        assert proofs == [("lineage", 1, 0.0), ("lineage", 1, 0.0)]
    else:
        assert len(proofs) == 2 and all(k == "lineage" and open_flag == 0 and exit_at >= window[0] for k, open_flag, exit_at in proofs)

    sel = index.stop_candidate_ids(selectors, window=window, limit=64)
    assert sel.complete is True and run.id in sel.unique_run_ids
    if mode == "freeze":
        assert run.id not in index.stop_candidate_ids(selectors, window=None, limit=64).unique_run_ids

    other_sel = index.stop_candidate_ids({"other-scope": ({"other-scope"}, "other-scope", None)}, window=None, limit=64)
    assert other_sel.unique_run_ids == (other.id,)

    # 定位缺失期间公开入口必须显式报错，绝不静默返回空列表。
    with pytest.raises(SubagentRunIndexUnavailable):
        stop_scope_runs(manager, {"stop-scope"}, "stop-scope", None, window=window, limit=64)

    # 恢复定位与规范文件后，多轮维护收敛，公开入口重新选中同一 run。
    if drop_canonical:
        canonical.write_bytes(original_canonical)
    locator.write_bytes(original_locator)
    restored_steps = [index.backfill_stop_obligations(service.load, batch_size=64) for _ in range(3)]
    assert all(step["stop_ready"] is True and step["errors"] == [] for step in restored_steps)
    after_restore_public = [
        t.id for t in stop_scope_runs(manager, {"stop-scope"}, "stop-scope", None, window=window, limit=64)
    ]
    assert after_restore_public == [run.id]


def test_backfill_stop_obligations_retired_zero_exit_missing_run_has_zero_write_loop(tmp_path, monkeypatch):
    """已结清且无退出时间/开放责任的历史缺失记录只读推进游标并收口就绪，后续不再产生写循环。"""
    from pathlib import Path

    from agent_py_agent.agent.subagents.services.agent_run_state import CANONICAL_STATE_FILENAME
    from agent_py_agent.agent.subagents.services.persistence.service import (
        SubAgentPersistenceService,
    )

    monkeypatch.setattr(SubAgentPersistenceService, "_start_run_index_maintenance", lambda *_a, **_kw: None)
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    service = manager.persistence
    index = service.run_index

    retired = manager.create_run(goal="retired-zero-exit", root_id="hist-scope", parent_id="hist-scope", depth=1)
    manager.mutate(
        retired.id,
        lambda t: (setattr(t, "status", "DONE"), setattr(t, "runner_active_attempt_id", ""), setattr(t, "ended_at", 0.0)),
    )
    loaded = manager.load(retired.id)
    (manager.workspace / retired.id / "task.json").unlink()
    (manager.workspace / retired.id / "run.json").unlink()
    canonical = Path(loaded.agent_run_workspace_dir) / CANONICAL_STATE_FILENAME
    if canonical.exists():
        canonical.unlink()

    with index.connect(write=True) as db:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_index_ready', 0)")
        db.execute("INSERT OR REPLACE INTO meta VALUES ('stop_projection_revision', 0)")
        db.execute("INSERT OR REPLACE INTO stop_index_backfill(id, after_run_id, had_errors) VALUES (1, '', 0)")

    write_sql: list[str] = []
    orig_connect = index.connect

    @contextmanager
    def spy_connect(*, write: bool = False):
        with orig_connect(write=write) as db:
            if write:
                db.set_trace_callback(write_sql.append)
            try:
                yield db
            finally:
                if write:
                    db.set_trace_callback(None)

    monkeypatch.setattr(index, "connect", spy_connect)
    report = index.backfill_stop_obligations(service.load, batch_size=16)
    assert report["stop_ready"] is True and report["errors"] == []
    stop_dml = [
        stmt for stmt in write_sql
        if "stop_obligations" in stmt.lower() and stmt.lstrip().lower().startswith(("delete", "insert", "update"))
    ]
    assert stop_dml == [], stop_dml
    with index.committed() as db:
        assert db.execute("SELECT 1 FROM stop_obligations WHERE run_id=?", (retired.id,)).fetchone() is None

    write_sql.clear()
    second = index.backfill_stop_obligations(service.load, batch_size=16)
    assert second == {"stop_ready": True, "cursor": "", "processed": 0, "remaining": 0, "errors": []}
    assert write_sql == []
