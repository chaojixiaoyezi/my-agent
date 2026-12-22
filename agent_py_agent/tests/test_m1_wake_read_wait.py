"""The runtime notification reads through a real native close, within its existing deadline."""

import json
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db import recovery_guard, schema
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.cli.gateway_loops import _OwnerWakeHints
from agent_py_agent.tests.test_s2w4_due_wakeup import context_for

OWNERS = [
    ("local", "main", "main", "owners/local/main"),
    ("feishu", "user", "ou_wake_wait_fixture", "owners/providers/feishu/users/ou_wake_wait_fixture"),
]


def _result(label, owner, record):
    with (Path(os.environ["HOME"]) / f"779-{label}-{owner[0]}.json").open("x") as out:
        json.dump(record, out, sort_keys=True)


def _sqlite_error(error):
    return dict(
        type=type(error).__name__, reason=getattr(error, "reason", None),
        code=getattr(error, "sqlite_errorcode", None), name=getattr(error, "sqlite_errorname", None),
        detail=str(error),
    )


@pytest.mark.parametrize("owner", OWNERS, ids=["tui", "feishu"])
def test_native_last_close_does_not_drop_the_immediate_wake_hint(tmp_path, monkeypatch, caplog, owner):
    ctx, _, _ = context_for(tmp_path, owner_maintenance_scan_interval_seconds=60)
    path = tmp_path / owner[3] / "runtime.db"
    repo = RuntimeRepository(path)
    hints = _OwnerWakeHints(ctx)
    go, native_enter, native_exit, idle = (threading.Event() for _ in range(4))
    trace, observed_pages = {}, []
    close_native = recovery_guard._close_parked
    read_header = schema._read_runtime_schema_generation
    wait_worker = hints._runtime_work_event.wait
    refresh = hints._refresh_runtime
    read_page = RuntimeRepository.runtime_wake_page

    def watch_close(record):
        if record["path"] != path:
            return close_native(record)
        trace["close_start"] = time.perf_counter_ns()
        native_enter.set()
        try:
            return close_native(record)
        finally:
            trace["close_finish"] = time.perf_counter_ns()
            native_exit.set()

    def read_while_closing(conn, *, metadata_present=None):
        if threading.current_thread() is not hints._runtime_work_thread or "first_sql" in trace:
            return read_header(conn, metadata_present=metadata_present)
        initial = path.stat().st_mtime_ns
        go.set()
        assert native_enter.wait(3), "native retirement did not enter"
        observe_until = time.monotonic() + 0.1
        while not native_exit.is_set() and time.monotonic() < observe_until:
            if path.stat().st_mtime_ns != initial:
                trace["main_write_seen"] = time.perf_counter_ns()
                break
        trace["busy_timeout_ms"] = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        trace["first_sql"] = time.perf_counter_ns()
        try:
            return read_header(conn, metadata_present=metadata_present)
        except sqlite3.OperationalError as error:
            trace["native_error"] = _sqlite_error(error)
            raise
        finally:
            trace["first_sql_end"] = time.perf_counter_ns()

    def read_with_receipt(self, *, cursor, deadline):
        if self.db_path != path or threading.current_thread() is not hints._runtime_work_thread:
            return read_page(self, cursor=cursor, deadline=deadline)
        started = time.monotonic()
        receipt = {"budget_ms": round((deadline - started) * 1000, 3)}
        observed_pages.append(receipt)
        try:
            row, next_cursor = read_page(self, cursor=cursor, deadline=deadline)
            receipt.update(wake_id=row["wake_id"] if row is not None else None, has_cursor=next_cursor is not None)
            return row, next_cursor
        except (sqlite3.OperationalError, ProjectionReadUnavailableError) as error:
            receipt["error"] = _sqlite_error(error)
            raise
        finally:
            receipt["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)

    def end_of_refresh(*args, **kwargs):
        try:
            return refresh(*args, **kwargs)
        finally:
            trace["refresh_returned"] = True

    def wait_until_next_tick():
        if trace.get("refresh_returned"):
            idle.set()
        return wait_worker()

    def retire_last():
        assert go.wait(3), "notification did not reach its first native SQL"
        return recovery_guard.evict_parked_runtime_connection(path)

    try:
        with repo._short_parked_runtime_connection("fixture-wal-writer") as conn:
            conn.execute("CREATE TABLE fixture_close_work (id INTEGER PRIMARY KEY, blob BLOB)").close()
            conn.executemany("INSERT INTO fixture_close_work VALUES (?,?)", [(i, bytes(6000)) for i in range(256)]).close()
            conn.commit()
        with recovery_guard._PARKED_LOCK:
            assert recovery_guard._PARKED_PATH_COUNTS.get(path) == 1
        assert path.with_name("runtime.db-wal").stat().st_size > 1_000_000
        due = time.time() + 60
        wake = repo.upsert_wake(root_task_id="wake-wait-fixture", next_due_at=due)

        with monkeypatch.context() as patch, caplog.at_level(logging.WARNING), ThreadPoolExecutor(max_workers=1) as closer:
            patch.setattr(recovery_guard, "_close_parked", watch_close)
            patch.setattr(schema, "_read_runtime_schema_generation", read_while_closing)
            patch.setattr(RuntimeRepository, "runtime_wake_page", read_with_receipt)
            patch.setattr(hints, "_refresh_runtime", end_of_refresh)
            patch.setattr(hints._runtime_work_event, "wait", wait_until_next_tick)
            retired = closer.submit(retire_last)
            hints.start()
            assert idle.wait(5), "notification worker did not finish"
            assert retired.result(timeout=3)

        warnings = [row.getMessage() for row in caplog.records if "RUNTIME_WAKE_NOTICE_REFRESH_FAILED" in row.getMessage()]
        armed_row = hints.index.row(owner[:3])
        published = armed_row is not None and armed_row.get("next_wake_at") == due
        committed = RuntimeRepository(path, read_only=True, existing_only=True).read_runtime_wake(wake["wake_id"])
        expected = dict(wake_id=wake["wake_id"], status="pending", next_due_at=due)
        assert all(committed[key] == value for key, value in expected.items())
        overlap = trace.get("main_write_seen", float("inf")) <= trace["first_sql"] < trace["close_finish"]
        raw_times = {key + "_ms": round((trace[key] - trace["close_start"]) / 1e6, 4)
                     for key in ("main_write_seen", "first_sql", "first_sql_end", "close_finish") if key in trace}
        _result("last-close", owner, dict(raw_times=raw_times, schema_wait_ms=round(
            (trace["first_sql_end"] - trace["first_sql"]) / 1e6, 4),
            overlap=overlap, busy_timeout_ms=trace["busy_timeout_ms"], native_error=trace.get("native_error"),
            pages=observed_pages, hints_published=published, committed_verified=1, warnings=warnings))
        assert overlap, "test missed the native WAL close/backfill window"
        assert observed_pages[0].get("wake_id") == wake["wake_id"]
        assert len(observed_pages) == 1 and published and not warnings and not hints._hint_failures
        assert 0 < trace["busy_timeout_ms"] <= observed_pages[0]["budget_ms"]
    finally:
        hints.close()
        recovery_guard.retire_parked_runtime_connections(path)


def _rollback_exclusive(path):
    writer = sqlite3.connect(path, timeout=0)
    try:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        writer.execute("BEGIN EXCLUSIVE").close()
        writer.execute("UPDATE wake_queue SET retry_after=? WHERE root_task_id=?", (987, "wake-wait-fixture")).close()
    except BaseException:
        writer.close()
        raise
    return writer


@pytest.mark.parametrize("owner", OWNERS, ids=["tui", "feishu"])
def test_wake_page_contention_exhausts_only_its_existing_deadline(tmp_path, monkeypatch, owner):
    path = tmp_path / owner[3] / "runtime.db"
    writer = RuntimeRepository(path)
    due = time.time() + 60
    wake = writer.upsert_wake(root_task_id="wake-wait-fixture", next_due_at=due)
    reader = RuntimeRepository(path, read_only=True, existing_only=True)
    timeouts = []
    original = schema._read_runtime_schema_generation

    def observe(conn, *, metadata_present=None):
        timeouts.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        return original(conn, metadata_present=metadata_present)

    with monkeypatch.context() as patch, closing(_rollback_exclusive(path)) as exclusive:
        patch.setattr(schema, "_read_runtime_schema_generation", observe)
        entered = time.monotonic()
        deadline = entered + 0.080
        with pytest.raises((sqlite3.OperationalError, ProjectionReadUnavailableError)) as caught:
            reader.runtime_wake_page(deadline=deadline)
        elapsed = (time.monotonic() - entered) * 1000.0
        error = _sqlite_error(caught.value)
        assert exclusive.in_transaction
        assert len(timeouts) == 1
        _result("held-lock", owner, dict(elapsed_ms=round(elapsed, 4), native_timeout_ms=timeouts[0], error=error))
        assert error["name"] == "SQLITE_BUSY" or error["reason"] in {"sqlite_read_busy", "projection_read_deadline"}
        assert 0 < timeouts[0] <= 80
        # The existing whole-call deadline bounds the busy handler. Allow OS scheduling/teardown jitter,
        # not a second SQLite wait, retries or any successful observation after expiry.
        assert 60 <= elapsed <= 120
        exclusive.rollback()
    row, cursor = reader.runtime_wake_page(deadline=time.monotonic() + 1)
    assert (row["wake_id"], row["next_due_at"], row["retry_after"], cursor) == (wake["wake_id"], due, 0.0, None)


@pytest.mark.parametrize("owner", OWNERS, ids=["tui", "feishu"])
def test_existing_only_no_deadline_and_foreground_or_discovery_keep_zero_wait(tmp_path, monkeypatch, owner):
    path = tmp_path / owner[3] / "runtime.db"
    repo = RuntimeRepository(path)
    repo.upsert_wake(root_task_id="wake-wait-fixture", next_due_at=time.time() + 60)
    reader = RuntimeRepository(path, read_only=True, existing_only=True)
    waits = []
    original = schema._read_runtime_schema_generation

    def observe(conn, *, metadata_present=None):
        waits.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        return original(conn, metadata_present=metadata_present)

    with monkeypatch.context() as patch, closing(_rollback_exclusive(path)) as exclusive:
        patch.setattr(schema, "_read_runtime_schema_generation", observe)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            reader.next_runtime_wake()
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            reader.runtime_wake_deadline_for_discovery(now=time.time(), deadline=time.monotonic() + 1)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            reader.closed_gateway_task_binding(owner_id="fixture", task_id="fixture", run_id="fixture",
                                               agent_run_id="fixture", attempt_id="fixture", deadline=time.monotonic() + 1)
        assert waits == [0, 0, 0] and exclusive.in_transaction
        _result("keep-zero", owner, dict(wait_ms=waits))
        exclusive.rollback()


def test_existing_only_deadline_does_not_leave_a_longer_wait_on_reused_reader(tmp_path):
    from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_reuse

    path = tmp_path / "runtime.db"
    writer = RuntimeRepository(path)
    with writer._short_parked_runtime_connection("fixture-reuse-writer") as conn:
        # Nudge a real WAL-backed transaction, so the original stable reader can be reused.
        conn.execute("CREATE TABLE fixture_scope (value INTEGER)").close()
        conn.commit()
    reader = RuntimeRepository(path, read_only=True, existing_only=True)
    try:
        with sqlite_connection_reuse():
            with reader._runtime_connection(deadline=time.monotonic() + 1, busy_wait=True) as timed:
                native = timed._target
                budget = timed.execute("PRAGMA busy_timeout").fetchone()[0]
            with reader._runtime_connection() as untimed:
                assert untimed._target is native
                assert untimed.execute("PRAGMA busy_timeout").fetchone()[0] == 0
        _result("reused", OWNERS[0], dict(timed_ms=budget, untimed_ms=0, same_physical=True))
        assert 0 < budget <= 1000
    finally:
        recovery_guard.retire_parked_runtime_connections(path)
