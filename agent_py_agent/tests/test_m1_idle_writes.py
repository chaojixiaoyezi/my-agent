"""Idle writes: compare disk generations, then change one durable fact and reread it."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.capability.declarative_index import _write_index
from agent_py_agent.agent.collaboration.history_index import CollaborationHistoryIndex
from agent_py_agent.agent.conversation import guidance_pending_index as guidance
from agent_py_agent.agent.conversation import guidance_reply_obligations as obligations
from agent_py_agent.agent.conversation.guidance_pending_index import GuidancePendingIndex
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.conversation.session_task_pending_index import SessionTaskPendingIndex
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import inbox_fairness as inbox
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex, next_hint_revision
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import adapter, gateway_loops
from agent_py_agent.tests.kept_helpers import kept_json


def _mark(path):
    # A cold WAL read can create + unlink both sidecars before returning.
    # The containing directory must be unchanged too.
    os.utime(path, (1_600_000_000, 1_600_000_000))
    return path.stat().st_mtime_ns


def test_role_index_skip_and_repair(tmp_path):
    path = tmp_path / "role_templates.jsonl"
    assert _write_index(path, []) == 0
    assert path.read_bytes() == b""
    assert _write_index(path, [{"id": "first"}]) == 1
    before = _mark(path)
    assert _write_index(path, [{"id": "first"}]) == 1
    assert path.stat().st_mtime_ns == before
    assert _write_index(path, [{"id": "second"}]) == 1
    assert json.loads(path.read_text()) == {"id": "second"}
    path.write_bytes(b"x")
    _write_index(path, [{"id": "second"}])
    assert json.loads(path.read_text()) == {"id": "second"}


def test_ack_replay_does_not_dirty_rollback_database(tmp_path):
    storage = NS(root=tmp_path, guidance_reply_obligations_path=tmp_path / "obligations.sqlite3")

    def publish(key):
        entry = NS(guidance_id=key, target_type="task", target_id="job",
                   metadata={"kind": "active_turn_user_input", "thread_id": "thread", "dedupe_key": key})
        obligations.register(storage, [entry])

    publish("first")
    before = _mark(tmp_path)
    version = storage.guidance_reply_obligations_path.stat().st_mtime_ns
    publish("first")
    assert (tmp_path.stat().st_mtime_ns, storage.guidance_reply_obligations_path.stat().st_mtime_ns) == (before, version)
    publish("second")
    with closing(sqlite3.connect(storage.guidance_reply_obligations_path)) as db:
        assert db.execute("SELECT input_id FROM replies ORDER BY rowid").fetchall() == [("first",), ("second",)]


def test_guidance_no_repeat_chmod_or_write_transaction(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    store.guidance.append_once({"target_type": "task", "target_id": "job", "message": "fixture",
                                "sender": "synthetic"}, dedupe_key="fixture")
    ledger = store.guidance.ledger
    receipt = ledger.read_receipt(store.storage.guidance_dedupe_path("fixture"))
    index = GuidancePendingIndex(store.storage, ledger)
    index.publish(receipt)
    statements = []
    borrow = guidance.scoped_connection

    @contextmanager
    def traced(*args, **kwargs):
        with borrow(*args, **kwargs) as conn:
            conn.set_trace_callback(statements.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    monkeypatch.setattr(guidance, "scoped_connection", traced)
    initial = index.path.stat().st_ctime_ns
    index.publish(receipt)
    assert index.path.stat().st_ctime_ns == initial
    assert not any(sql.startswith(("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE")) for sql in statements)
    index.publish(replace(receipt, status="consumed"))
    with closing(sqlite3.connect(index.path)) as db:
        assert db.execute("SELECT status FROM pending WHERE id=?", (receipt.entry.guidance_id,)).fetchone() == ("consumed",)


def test_scheduler_discovery_and_empty_claim(tmp_path):
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    owner = {"provider": "feishu", "kind": "user", "id": "fixture"}
    before = _mark(tmp_path)
    assert index.next_due_at() is None
    assert index.owner_due_projection(owner, deadline=time.monotonic() + 5) is None
    assert index.repair_due_projection_page(tmp_path, now=1, limit=4, retry_delay=1, slice_seconds=5) is None
    assert index.claim_due_owners(now=1, conservative_legacy=True) == []
    assert tmp_path.stat().st_mtime_ns == before
    index.publish_due(owner, 20, now=2)
    assert index.next_due_at() == 20
    before = _mark(tmp_path)
    assert index.claim_due_owners(now=3, conservative_legacy=True) == []
    assert tmp_path.stat().st_mtime_ns == before
    assert len(index.claim_due_owners(now=20, conservative_legacy=True)) == 1
    assert index.claim_due_owners(now=20, conservative_legacy=True) == []


@pytest.mark.parametrize("owner", [("local", "main", "main"), ("feishu", "user", "fixture")])
def test_activity_idle_reads_and_changed_deadline(tmp_path, owner):
    index = OwnerActivityIndex(tmp_path / "activity.sqlite3")
    index.note_facts(owner, False, False, revision=next_hint_revision())
    before = _mark(tmp_path)
    assert not index.priority_owners(now=10, facts_before=0, limit=5)
    assert not index.due_owners("runtime_wake", now=10, limit=5)
    assert index.row(owner)["next_wake_at"] is None
    assert tmp_path.stat().st_mtime_ns == before
    index.note_deadline(owner, "runtime_wake", 10, revision=next_hint_revision())
    assert index.due_owners("runtime_wake", now=10, limit=5) == [owner]


def test_runtime_discovery_does_not_heat_cold_wal(tmp_path):
    writer = RuntimeRepository(tmp_path / "runtime.db")
    reader = RuntimeRepository(writer.db_path, read_only=True, existing_only=True)
    before = _mark(tmp_path)
    assert reader.runtime_wake_deadline_for_discovery(now=15, deadline=time.monotonic() + 5) is None
    assert tmp_path.stat().st_mtime_ns == before
    writer.upsert_wake(root_task_id="fixture", next_due_at=10, kind="sleep")
    assert reader.runtime_wake_deadline_for_discovery(now=15, deadline=time.monotonic() + 5) == 15


def test_inbox_empty_probe_then_new_ticket(tmp_path, monkeypatch):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        ensure_gateway_folders(paths)
        with inbox._connect(paths, create=True) as db:
            assert db is not None
        parent = inbox._ledger(paths).parent
        before = _mark(parent)
        opens = []
        connect = sqlite3.connect

        def observe(database, *args, **kwargs):
            if inbox._ledger(paths).name in str(database):
                opens.append(str(database))
            return connect(database, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", observe)
            assert inbox.reconcile_gateway_inbox(paths, limit=4, slice_ms=200) is None
        assert opens and all("mode=ro" in uri for uri in opens)
        assert parent.stat().st_mtime_ns == before
        with inbox._connect(paths) as db:
            db.execute("INSERT INTO inbox_reservations VALUES(?,?,?,?,?,?,?,?)",
                       ("first", "ticket", "fixture", 1, "test", 0, "", time.time() + 3600))
        assert 0 < inbox.reconcile_gateway_inbox(paths, limit=4, slice_ms=200) <= 3600


def test_session_task_change_observation_leaves_no_sidecars(tmp_path):
    root = tmp_path / "session_tasks"
    root.mkdir()
    index = SessionListIndex(root, kind="session_task", reader=lambda path: ({}, None))
    epoch, head, rows = index.task_change_page(None, 0, limit=2)
    before = _mark(tmp_path)
    assert index.task_change_page(epoch, head, limit=2) == (epoch, head, rows)
    assert tmp_path.stat().st_mtime_ns == before
    (root / "new.json").write_text("{}")
    assert index.task_change_page(epoch, head, limit=2)[0] != epoch


def test_learning_idle_refresh_rechecks_new_source(tmp_path):
    root = tmp_path / "session_tasks"
    root.mkdir()
    index = SessionTaskPendingIndex(root, reader=lambda path: (json.loads(path.read_text()), None))

    def refresh():
        return index.refresh_page(budget=RetentionScanBudget.default())

    first = refresh()
    assert first["coverage"] == "complete"
    before = _mark(tmp_path)
    assert refresh() == first
    assert tmp_path.stat().st_mtime_ns == before
    (root / "new.json").write_text(json.dumps({"status": "done", "metadata": {
        "task_learning_enqueue": {"status": "pending"}}}))
    assert refresh()["generation"] != first["generation"]
    with closing(sqlite3.connect(index.path)) as db:
        assert db.execute("SELECT path FROM entries").fetchall() == [("new.json",)]


def test_gateway_periodic_heartbeat_is_not_a_per_request_lease(tmp_path, monkeypatch):
    samples = []
    monkeypatch.setattr(gateway_loops, "threading", NS(
        Thread=lambda **kw: NS(start=lambda: None), Lock=nullcontext,
        Event=lambda: NS(set=lambda: None)))
    monkeypatch.setattr(gateway_loops, "_run_periodic_ticks",
                        lambda stop, tick, site, cadence, **kw: samples.append(cadence(None)))
    gateway_loops._gateway_heartbeat_loop(NS(paths=gateway_paths_from_root(tmp_path)), NS(is_set=lambda: False))
    assert samples == [10.0]


def test_adapter_heartbeat_period(tmp_path, monkeypatch):
    now = [0.]
    writes = []

    def wait(seconds):
        now[0] += seconds
        return now[0] >= 21

    monkeypatch.setattr(adapter, "signal", NS(signal=lambda *args: None, SIGINT=2, SIGTERM=15))
    monkeypatch.setattr(adapter, "time", NS(monotonic=lambda: now[0]))
    monkeypatch.setattr(adapter, "_write_adapter_state_guarded", lambda *args: writes.append(now[0]))
    adapter._wait_for_adapter_shutdown(
        NS(runtime_channel_statuses=lambda: {}), NS(root=tmp_path), NS(is_set=lambda: now[0] >= 21, wait=wait),
    )
    assert writes == [10., 20.]


@pytest.mark.parametrize("expire_checkpoint", [False, True])
def test_terminal_rotates_during_coalescing_and_flushes_debt_change(tmp_path, monkeypatch, expire_checkpoint):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        ensure_gateway_folders(paths)
        position = paths.root / "projection_state/terminal_cursor.json"
        now = [time.time()]
        clock = [time.monotonic()]
        after = []
        drained = [False]
        fake = NS(blocking=False, discovery_advanced=False, terminal_work_state=lambda: (drained[0], 0))

        def page(index, directory, **options):
            after.append(options["after"])
            if len(after) > 4:
                return (), 0
            return ((f"test-{len(after)}", 1),), None

        # 位置合并看墙钟；单独的末次写入预算与底层原子写必须共用单调钟。
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(recovery, "time", NS(monotonic=time.monotonic, time=lambda: now[0]))
        monkeypatch.setattr(recovery, "RecoveryPendingIndex", lambda *a, **kw: fake)
        monkeypatch.setattr(recovery, "_recorded_terminal_page", page)
        monkeypatch.setattr(recovery, "_refresh_terminal_discovery", lambda *a, **kw: True)
        monkeypatch.setattr(recovery, "_ack_terminal_projection", lambda *a: True)

        def tick(*, deferred=False):
            report = {}
            assert recovery.repair_gateway_terminal_projections(paths, agent=None, slice_ms=5000, page_report=report) == (0, [])
            assert report["cursor_contended"] is deferred
            assert report.get("budget_exhausted", False) is deferred
            assert report["scan_pending"] is (not drained[0] or deferred)
            return json.loads(position.read_text())

        first = tick()
        assert first["settlement_pending"] is True
        now[0] += 5
        assert tick() == first
        now[0] += 55
        third = tick()
        assert third["last_name"] == "test-3.json"
        assert after == ["", "test-1", "test-2"]
        drained[0] = True
        if expire_checkpoint:
            write = recovery._write_terminal_projection_cursor

            def slow_write(path, state, **kwargs):
                assert state.settlement_pending is False
                clock[0] += recovery._TERMINAL_RECOVERY_FINAL_IO_SECONDS
                return write(path, state, **kwargs)

            # 精确耗尽末次写入预算：旧盘面不得冒充已清账，下一拍即使空页也要补写。
            with monkeypatch.context() as mp:
                mp.setattr(recovery, "_write_terminal_projection_cursor", slow_write)
                assert tick(deferred=True) == third
        assert tick()["settlement_pending"] is False
        assert after[3:] == (["test-3", "test-4"] if expire_checkpoint else ["test-3"])


def test_terminal_archive_scan_progress_is_not_rewritten_each_page(tmp_path):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        ensure_gateway_folders(paths)
        segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)
        folder = paths.root / "input_receipts"
        folder.mkdir(exist_ok=True)
        for i in range(4):
            (folder / f".ignored-{i}").touch()

        def tick(now):
            result = segments.compact_legacy_gateway_terminal_slice(paths, max_entries=1, max_ms=5000,
                                                                    now=now, unlink_grace_seconds=0)
            assert not result["errors"] and result["scanned_entries"] == 1
            with segments._segment_index(paths) as db:
                return db.execute("SELECT state FROM gw_seg_scan WHERE id=1").fetchone()[0]

        first = tick(200.)
        assert tick(210.) == first
        assert tick(260.) != first


def test_collaboration_cold_install_one_commit_then_no_write(tmp_path, monkeypatch):
    from agent_py_agent.agent.io import sqlite_pool

    ddl = []
    connect = sqlite_pool.open_budgeted_sqlite

    def observed(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: ddl.append(db.in_transaction)
                              if sql.strip().startswith("CREATE ") else None)
        return db

    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", observed)
    history = CollaborationHistoryIndex(tmp_path)
    assert ddl and all(ddl)
    before = _mark(tmp_path)
    stamp = history.path.stat().st_mtime_ns
    CollaborationHistoryIndex(tmp_path)
    assert (tmp_path.stat().st_mtime_ns, history.path.stat().st_mtime_ns) == (before, stamp)
    with closing(sqlite3.connect(history.path)) as db:
        assert db.execute("SELECT value FROM meta WHERE key='cases_complete'").fetchone() == ("1",)
        assert db.execute("SELECT value FROM meta WHERE key='handoffs_complete'").fetchone() == ("1",)


def test_source_discovery_already_complete_still_checks_epoch(tmp_path):
    from agent_py_agent.agent.scheduler.source_owner_index import SourceOwnerIndexError

    index = SchedulerDueIndex(tmp_path / "discovery.db")
    epoch = index.source_projection_epoch()
    assert not index.source_discovery_ready()
    index.mark_source_discovery_complete(expected_epoch=epoch)
    before = _mark(tmp_path)
    assert index.source_discovery_ready()
    index.mark_source_discovery_complete(expected_epoch=epoch)
    with pytest.raises(SourceOwnerIndexError):
        index.mark_source_discovery_complete(expected_epoch="stale")
    assert tmp_path.stat().st_mtime_ns == before


def test_legacy_early_claim_and_active_wal_visibility(tmp_path):
    index = SchedulerDueIndex(tmp_path / "legacy.db")
    owner = {"provider": "feishu", "kind": "user", "id": "fixture"}
    index.publish_due(owner, 120, now=1)
    with closing(sqlite3.connect(index.path)) as writer:
        writer.execute("UPDATE scheduler_due_owners SET projection_at=NULL")
        assert index.next_due_at(conservative_legacy=True) == 120
        writer.commit()
        assert index.next_due_at(conservative_legacy=True) == 90
        assert index.claim_due_owners(now=89, conservative_legacy=True) == []
        assert len(index.claim_due_owners(now=90, conservative_legacy=True)) == 1
        assert index.claim_due_owners(now=90, conservative_legacy=True) == []


def test_scheduler_history_installed_checkpoint_and_idle_maintenance(tmp_path):
    from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex

    source = tmp_path / "history.jsonl"
    source.write_bytes(b"")
    owner = {"provider": "feishu", "kind": "user", "id": "fixture"}
    index = SchedulerHistoryIndex(source, owner, None)
    assert index.maintain(max_bytes=64, deadline=0)["complete"]
    before = _mark(tmp_path)
    reopened = SchedulerHistoryIndex(source, owner, None)
    assert reopened.checkpoint(deadline=time.monotonic() + 5).complete
    quiet = reopened.maintain(max_bytes=64, deadline=0)
    assert quiet["complete"] and not quiet["cleanup_pending"]
    assert not quiet["rows"] and not quiet["bytes"] and not quiet["purged"]
    assert tmp_path.stat().st_mtime_ns == before
    source.write_bytes(b"\n")
    assert not reopened.checkpoint().complete
    assert reopened.maintain(max_bytes=64, deadline=0)["cursor"] == 1
    assert index.checkpoint().complete


def test_runtime_idle_closeout_read_and_cursor_rewind(tmp_path):
    writer = RuntimeRepository(tmp_path / "runtime.db")
    repo = RuntimeRepository(writer.db_path, existing_only=True)
    before = _mark(tmp_path)
    assert repo.next_open_task_runs_reconcile_page() == []
    assert tmp_path.stat().st_mtime_ns == before
    key = "task_run_closeout.cursor"
    with writer.transaction() as db:
        db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)",
                   (key, json.dumps({"after_created_at": 123, "after_task_run_id": "prior"})))
    assert repo.next_open_task_runs_reconcile_page() == []
    with closing(sqlite3.connect(writer.db_path)) as db:
        assert db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone() == ("{}",)


@pytest.mark.parametrize("reason", ["sqlite_hot_journal", "projection_generation_changed"])
def test_history_observation_failure_preserves_writer_recovery(tmp_path, monkeypatch, reason):
    from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
    from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex

    source = tmp_path / "history.jsonl"
    source.write_bytes(b"")
    owner = {"provider": "local", "kind": "main", "id": "main"}
    origin = SchedulerHistoryIndex(source, owner, None)

    def busy(*args, **kwargs):
        raise ProjectionReadUnavailableError(reason, reason=reason, retryable=True)

    with monkeypatch.context() as mp:
        mp.setattr(SchedulerHistoryIndex, "_probe", busy)
        with pytest.raises(ProjectionReadUnavailableError):
            origin.checkpoint()
        reopened = SchedulerHistoryIndex(source, owner, None)
        assert reopened.maintain(max_bytes=64, deadline=0)["complete"]
    assert origin.checkpoint().complete


def test_history_transient_generation_retries_without_writable_open(tmp_path, monkeypatch):
    from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
    from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex

    source = tmp_path / "history.jsonl"
    source.write_bytes(b"")
    index = SchedulerHistoryIndex(source, {}, None)
    assert index.maintain(max_bytes=64, deadline=0)["complete"]
    before = _mark(tmp_path)
    probe = index._probe
    probes = []

    def once(**kwargs):
        probes.append(True)
        if len(probes) == 1:
            raise ProjectionReadUnavailableError("retry", reason="projection_generation_changed", retryable=True)
        return probe(**kwargs)

    monkeypatch.setattr(index, "_probe", once)
    assert index.maintain(max_bytes=64, deadline=0)["complete"]
    assert len(probes) == 2
    assert tmp_path.stat().st_mtime_ns == before

    def unknown(**kwargs):
        raise ProjectionReadUnavailableError("unverified")

    monkeypatch.setattr(index, "_probe", unknown)
    with pytest.raises(ProjectionReadUnavailableError):
        index.maintain(max_bytes=64, deadline=0)
    assert tmp_path.stat().st_mtime_ns == before


@pytest.mark.parametrize("owner_id", ["main", "fixture-feishu"])
def test_only_explicit_stop_prepares_runtime_read_facilities(tmp_path, owner_id):
    from agent_py_agent.agent.gateway_parts.standalone_runtime_inventory import (
        StopInventoryBlocked,
        runtime_responsibility_snapshot,
    )
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    owner = NS(home_dir=tmp_path, owner_id=owner_id)
    path = runtime_db_path(tmp_path)
    RuntimeRepository(path)
    sides = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm")]
    before = _mark(tmp_path)
    with pytest.raises(StopInventoryBlocked, match="runtime_read_facilities_missing"):
        runtime_responsibility_snapshot(owner)
    assert not any(side.exists() for side in sides)
    assert tmp_path.stat().st_mtime_ns == before
    assert runtime_responsibility_snapshot(owner, prepare_read_facilities=True) is None
    identities = [side.stat().st_ino for side in sides]
    before = _mark(tmp_path)
    assert runtime_responsibility_snapshot(owner)["digest"]
    assert [side.stat().st_ino for side in sides] == identities
    assert tmp_path.stat().st_mtime_ns == before


@pytest.mark.parametrize("restart", [False, True])
def test_terminal_retry_wrap_survives_loss_of_in_memory_progress(tmp_path, monkeypatch, restart):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
    from agent_py_agent.tests.test_b3_stream_recovery_progress import _claim, _terminalize

    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        ensure_gateway_folders(paths)
        first = _terminalize(paths, _claim(paths, "a-slow"), ok=True)
        last = _terminalize(paths, _claim(paths, "b-ready"), ok=True)
        for canonical in (first, last):
            recovery._project_recovered_terminal_response(paths, canonical.stem, True)
        index = RecoveryPendingIndex(paths.root)
        index.refresh("terminal", paths.terminal, force=True)
        pending, _ = index.page("terminal")
        assert pending[0] == first.stem
        clock = [time.monotonic()]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        recovery._defer_terminal_projection(first, pending[1])
        due = recovery._TERMINAL_RETRY[first][2]
        cursor = paths.root / "projection_state/terminal_cursor.json"

        def advance(limit):
            report = {}
            assert recovery.repair_gateway_terminal_projections(
                paths, agent=None, limit=limit, slice_ms=5000, page_report=report,
            ) == (0, [])
            return json.loads(cursor.read_text())["last_name"], report

        assert advance(2)[0] == last.name
        assert index.page("terminal") == (pending,)
        position, report = advance(1)
        assert position == last.name and report["retry_due_at"] == due
        assert recovery._TERMINAL_VISIT_PROGRESS[cursor][1] == first.name
        assert index.page("terminal") == (pending,)
        if restart:
            # 只丢掉进程内两项临时状态，重新打开磁盘待核索引和游标。
            with recovery._TERMINAL_RETRY_GATE:
                recovery._TERMINAL_VISIT_PROGRESS.pop(cursor, None)
                recovery._TERMINAL_RETRY.pop(first)
            index = RecoveryPendingIndex(paths.root)
        else:
            clock[0] = due - 0.001
            assert advance(1)[1]["retry_due_at"] == due
            assert index.page("terminal") == (pending,)
            clock[0] = due
        assert advance(1)[1]["retry_due_at"] is None
        assert not index.page("terminal")


def test_due_minimum_index_exists_after_v1_migration_and_same_version_restore(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE scheduler_due_owners (
                provider TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
                next_due_at REAL NOT NULL, lease_until REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL, PRIMARY KEY (provider, owner_kind, owner_id));
            CREATE TABLE scheduler_due_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL);
            CREATE INDEX scheduler_due_owner_ready_idx ON scheduler_due_owners (next_due_at, lease_until);
            INSERT INTO scheduler_due_owners VALUES ('feishu', 'user', 'fixture', 10, 20, 1);
            PRAGMA user_version=1;
        """)

    def check_plan(target):
        index = SchedulerDueIndex(target)
        stamp = _mark(tmp_path)
        assert index.next_due_at() == 20
        with index._read_connection() as reader:
            plan = reader.execute(
                "EXPLAIN QUERY PLAN SELECT MIN(MAX(next_due_at,lease_until)) FROM scheduler_due_owners"
            ).fetchall()
            assert any("SEARCH" in row[3] and "scheduler_due_owner_wake_idx" in row[3] for row in plan)
            assert any(row[1] == -2 for row in reader.execute("PRAGMA index_info(scheduler_due_owner_wake_idx)"))
        assert tmp_path.stat().st_mtime_ns == stamp

    check_plan(path)
    restored = tmp_path / "restored.db"
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(restored)) as copy:
        source.backup(copy)
        copy.execute("DROP INDEX scheduler_due_owner_wake_idx")
    check_plan(restored)


def test_scheduler_first_slice_reuses_install_writer_and_rechecks_source(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex

    source = tmp_path / "history.jsonl"
    source.write_bytes(b"\n")
    index = SchedulerHistoryIndex(source, {"provider": "feishu", "kind": "user", "id": "fixture"}, None, read_only=True)
    before = index.checkpoint()
    assert before.generation == 0 and before.needs_catch_up(64)
    opens = []
    connect = index._connect

    def observed(**kwargs):
        opens.append(kwargs.get("read_only", False))
        return connect(**kwargs)

    source.write_bytes(b"\n\n")
    monkeypatch.setattr(index, "_connect", observed)
    deadline = time.monotonic() + 5
    result = index.maintain(max_bytes=64, deadline=deadline, io_deadline=deadline, checkpoint=before)
    assert opens == [False]
    assert result["complete"] and result["cursor"] == 2 == index.checkpoint().cursor


def test_terminal_durability_publishes_closeout_debt_before_derived_work(tmp_path):
    from agent_py_agent.agent.gateway_parts.durable_commit import (
        TERMINAL_COMMIT_TOKEN,
        terminal_confirmation_path,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    canonical = paths.terminal / "fixture.json"
    payload = {TERMINAL_COMMIT_TOKEN: "fixture-token", "capability_closeout": {"acknowledged": False}}
    canonical.write_text(json.dumps(payload), encoding="utf-8")
    recovery._confirm_terminal_durability(canonical, payload, trusted_root=paths.root)
    marker = kept_json(terminal_confirmation_path(canonical))
    assert marker[TERMINAL_COMMIT_TOKEN] == "fixture-token" and marker["capability_closeout_pending"] is True
    assert not recovery._terminal_projection_marker_matches(paths, canonical)


def test_terminal_discovery_keeps_committed_page_if_next_read_expires(tmp_path, monkeypatch):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        ensure_gateway_folders(paths)
        index = recovery.RecoveryPendingIndex(paths.root)
        with index.connect():
            pass
        now = [time.monotonic()]
        refresh = recovery.RecoveryPendingIndex.refresh

        def observed(self, *args, **kwargs):
            result = refresh(self, *args, **kwargs)
            now[0] += 0.030
            return result

        monkeypatch.setattr(time, "monotonic", lambda: now[0])
        monkeypatch.setattr(recovery.RecoveryPendingIndex, "refresh", observed)
        page = {}
        assert recovery.repair_gateway_terminal_projections(
            paths, agent=None, full_scan=True, slice_ms=25, page_report=page,
        ) == (0, [])
        assert page["budget_exhausted"] and page["scan_pending"]
        assert page["discovery_advanced"] and not page["discovery_pending"]
