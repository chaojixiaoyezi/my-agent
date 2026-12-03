"""READY 对账的真实 SQLite 争用、短提交与续点验证。"""

import errno
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import request_ready_index as ready
from agent_py_agent.tests.test_takeover_l03_request_ready_index import _paths, _payload, _write


def _sql(db, statement, params=()):
    with closing(sqlite3.connect(db, timeout=0)) as connection, connection:
        return connection.execute(statement, params).fetchall()


def _settle(inbox):
    for _ in range(40):
        if not ready.reconcile_ready_slice(inbox):
            return
    pytest.fail("ready index did not settle")


def _trace_writes(monkeypatch):
    real = ready.private_projection_connection
    write_batches = []

    @contextmanager
    def trace(*args, **kwargs):
        with real(*args, **kwargs) as connection:
            statements = []
            if not kwargs.get("read_only"):
                connection.set_trace_callback(statements.append)
                write_batches.append(statements)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)

    monkeypatch.setattr(ready, "private_projection_connection", trace)
    return write_batches


def _hold_sqlite_writer(db, started, release, *, exclusive=False):
    with closing(sqlite3.connect(db, timeout=0)) as connection:
        connection.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
        started.set()
        assert release.wait(5)
        connection.rollback()


@pytest.mark.parametrize(("exclusive", "phase"), ((False, "publish"), (True, "snapshot")))
def test_real_sqlite_busy_repeatedly_defers_and_retains_hint(tmp_path, exclusive, phase):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    target = paths.inbox / "legacy.json"
    payload = _payload(target.stem)
    _write(target, payload)
    db = ready._database(paths.inbox)
    checkpoint = _sql(db, "SELECT stamp,cookie,complete FROM sweep")
    started, release = Event(), Event()
    wake_rows = []
    deferrals = []

    def wake():
        with locked_json_path(db, blocking=False):
            wake_rows.extend(_sql(db, "SELECT name,dirty FROM requests"))

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(_hold_sqlite_writer, db, started, release, exclusive=exclusive)
        try:
            assert started.wait(5)
            for index in range(4):
                assert ready.reconcile_ready_slice(
                    paths.inbox, stale_names=(target.name,) if index == 0 else (),
                    deadline=time.monotonic() + 1, on_deferred=deferrals.append, on_ready=wake,
                )
            assert deferrals == [ready.ReadyReconcileDeferral(phase, "contention", sqlite3.SQLITE_BUSY)] * 4
            assert ready._peek_coalesced_ready_names(paths.inbox) == (target.name,)
            assert wake_rows == []
        finally:
            release.set()
        holder.result(timeout=5)

    assert _sql(db, "SELECT stamp,cookie,complete FROM sweep") == checkpoint
    assert ready.reconcile_ready_slice(
        paths.inbox, deadline=time.monotonic() + 1,
        on_deferred=deferrals.append, on_ready=wake,
    )
    assert wake_rows == [(target.name, 0)]
    assert ready.select_ready_requests(paths.inbox).candidates == ((target, payload),)


def test_expiry_during_batch_rolls_back_rows_checkpoints_and_wakes(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    for name in ("work-1", "work-2"):
        _write(paths.inbox / f"{name}.json", _payload(name))
    db = ready._database(paths.inbox)
    sweep_before = _sql(db, "SELECT stamp,cookie,complete FROM sweep")
    audit_before = _sql(db, "SELECT name,next_at,dirty_after FROM audit")
    deadline = time.monotonic() + 60
    tick = [deadline - 1]
    monkeypatch.setattr(ready, "time", SimpleNamespace(time=time.time, monotonic=lambda: tick[0]))
    publish = ready._publish

    def slow_publish(*args, **kwargs):
        due = publish(*args, **kwargs)
        tick[0] = deadline
        return due

    seen = []
    with monkeypatch.context() as patch:
        patch.setattr(ready, "_publish", slow_publish)
        assert ready.reconcile_ready_slice(
            paths.inbox, deadline=deadline, on_deferred=seen.append,
            on_ready=lambda: pytest.fail("uncommitted publication woke dispatch"),
        )
    assert len(seen) == 1 and seen[0].reason == "deadline"
    assert seen[0].phase == "publish"
    assert _sql(db, "SELECT name FROM requests") == []
    assert _sql(db, "SELECT name FROM sqlite_master WHERE name='active_members'") == []
    assert _sql(db, "SELECT stamp,cookie,complete FROM sweep") == sweep_before
    assert _sql(db, "SELECT name,next_at,dirty_after FROM audit") == audit_before

    tick[0] = deadline - 1
    _settle(paths.inbox)
    assert _sql(db, "SELECT name,dirty FROM requests ORDER BY name") == [
        ("work-1.json", 0), ("work-2.json", 0),
    ]


def test_expiry_during_cold_schema_initialization_keeps_selection_pending(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    target = paths.inbox / "legacy.json"
    payload = _payload(target.stem)
    _write(target, payload)
    db = ready._database(paths.inbox)
    deadline = time.monotonic() + 60
    tick = [deadline - 1]
    monkeypatch.setattr(ready, "time", SimpleNamespace(time=time.time, monotonic=lambda: tick[0]))
    initialize = ready._initialize

    def expire_before_audit(connection):
        def trace(statement):
            if "CREATE TABLE IF NOT EXISTS sweep" in statement:
                tick[0] = deadline

        connection.set_trace_callback(trace)
        try:
            initialize(connection)
        finally:
            connection.set_trace_callback(None)

    deferrals = []
    with monkeypatch.context() as patch:
        patch.setattr(ready, "_initialize", expire_before_audit)
        assert ready.reconcile_ready_slice(paths.inbox, deadline=deadline, on_deferred=deferrals.append)
    assert len(deferrals) == 1 and deferrals[0].phase == "initialize" and deferrals[0].reason == "deadline"
    assert _sql(db, "PRAGMA user_version") == [(0,)]
    assert _sql(db, "SELECT name FROM sqlite_schema WHERE type='table'") == []
    pending = ready.select_ready_requests(paths.inbox)
    assert pending.more and not pending.candidates

    tick[0] = deadline - 1
    _settle(paths.inbox)
    assert _sql(db, "PRAGMA user_version") == [(3,)]
    assert _sql(db, "PRAGMA auto_vacuum") == [(2,)]
    assert ready.select_ready_requests(paths.inbox).candidates == ((target, payload),)


def test_postcommit_expiry_replays_ready_and_future_callbacks(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    db = ready._database(paths.inbox)
    now = time.time()
    future = now + 120
    later = _payload(
        "later", due=future,
        active_turn_recovery={
            "schema_version": "gateway_active_turn_recovery.v1",
            "request_id": "later",
            "attempt_id": "attempt-later",
            "provider_backoff_key": "route-a",
            "provider_backoff_generation": 7,
            "provider_admission_deferred": True,
            "provider_retry_deadline_at": now + 60,
        },
    )
    _write(paths.inbox / "now.json", _payload("now"))
    _write(paths.inbox / "later.json", later)
    deadline = time.monotonic() + 60
    tick = [deadline - 1]
    monkeypatch.setattr(ready, "time", SimpleNamespace(time=time.time, monotonic=lambda: tick[0]))
    confirm = ready._confirm_ready_batch
    wakes, future_callbacks, deferrals = [], [], []
    notifications = {
        "on_ready": lambda: wakes.append(_sql(db, "SELECT name FROM requests WHERE dirty=0 ORDER BY name")),
        "discovered_future": lambda path, payload: future_callbacks.append((path.name, payload["id"])),
        "on_deferred": deferrals.append,
    }

    def expired_after_commit(inbox, budget, applied, ready_names, deferred, discovered, on_change, on_ready):
        assert _sql(db, "SELECT name,dirty FROM requests ORDER BY name") == [("later.json", 0), ("now.json", 0)]
        tick[0] = deadline
        return confirm(inbox, budget, applied, ready_names, deferred, discovered, on_change, on_ready)

    with monkeypatch.context() as patch:
        patch.setattr(ready, "_confirm_ready_batch", expired_after_commit)
        assert ready.reconcile_ready_slice(paths.inbox, deadline=deadline, **notifications)

    assert deferrals == [ready.ReadyReconcileDeferral("validate", "deadline")]
    assert wakes == future_callbacks == []
    assert set(ready._peek_coalesced_ready_names(paths.inbox)) == {"now.json", "later.json"}
    assert _sql(db, """SELECT due,backoff_key,backoff_generation,retry_deadline,revision=backoff_revision
                       FROM requests WHERE name='later.json'""") == [(now + 60, "route-a", 7, now + 60, 1)]

    tick[0] = deadline - 1
    ready.reconcile_ready_slice(paths.inbox, deadline=deadline, **notifications)
    assert wakes == [[("later.json",), ("now.json",)]]
    assert future_callbacks == [("later.json", "later")]
    assert ready._peek_coalesced_ready_names(paths.inbox) == ()


def test_unobserved_discovery_survives_loss_of_in_process_hints(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    target = paths.inbox / "legacy.json"
    due = time.time() + 600
    payload = _payload(target.stem, due=due)
    _write(target, payload)
    db = ready._database(paths.inbox)
    with monkeypatch.context() as patch:
        patch.setattr(ready, "_observe", lambda *_args: None)
        assert ready.reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 1)
    assert _sql(db, "SELECT name,dirty FROM requests") == [(target.name, 1)]
    previous = ready._peek_ready_hints(paths.inbox, limit=1)
    ready._ack_coalesced_ready_names(paths.inbox, previous, set(previous))
    assert not ready._peek_coalesced_ready_names(paths.inbox)
    discovered = []
    ready.reconcile_ready_slice(paths.inbox, discovered_future=lambda path, row: discovered.append((path, row)))
    _settle(paths.inbox)
    assert discovered == [(target, payload)]
    assert not ready.select_ready_requests(paths.inbox).candidates
    assert ready.select_ready_requests(paths.inbox, now=due).candidates == ((target, payload),)


def test_reconciliation_commits_thirty_candidates_in_short_batches(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)
    names = [f"burst-{index:02}" for index in range(30)]
    for name in names:
        _write(paths.inbox / f"{name}.json", _payload(name))
    write_batches = _trace_writes(monkeypatch)
    _settle(paths.inbox)
    rows_per_batch = [sum("UPDATE requests SET stamp" in sql for sql in batch) for batch in write_batches]
    assert sum(rows_per_batch) == 30
    assert max(rows_per_batch) <= 16
    assert [path.stem for path, _ in ready.select_ready_requests(paths.inbox).candidates] == names


def test_vacuum_uses_separate_write_scope_after_committed_publication(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    target = paths.inbox / "first.json"
    _write(target, _payload(target.stem))
    _settle(paths.inbox)
    _write(target, _payload(target.stem, created_at=2))
    db = ready._database(paths.inbox)
    _sql(db, "UPDATE audit SET next_at=0")
    write_batches = _trace_writes(monkeypatch)
    ready.reconcile_ready_slice(paths.inbox, deadline=time.monotonic() + 1)
    vacuum_batches = [batch for batch in write_batches if any("incremental_vacuum(8)" in sql for sql in batch)]
    assert len(vacuum_batches) == 1
    assert any(any("UPDATE requests SET stamp" in sql for sql in batch) for batch in write_batches)
    assert not any("UPDATE requests" in sql or "UPDATE audit" in sql or "UPDATE sweep" in sql
                   for sql in vacuum_batches[0])
    assert _sql(db, "SELECT next_at FROM audit")[0][0] > time.time()


def test_real_io_failure_is_not_classified_as_contention(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _settle(paths.inbox)

    def io_fault(_inbox):
        raise OSError(errno.EIO, "ready source observation failed")

    monkeypatch.setattr(ready, "_inbox_stamp", io_fault)
    with pytest.raises(OSError) as raised:
        ready.reconcile_ready_slice(
            paths.inbox, deadline=time.monotonic() + 1,
            on_deferred=lambda _item: pytest.fail("I/O error mislabeled as contention"),
        )
    assert raised.value.errno == errno.EIO
