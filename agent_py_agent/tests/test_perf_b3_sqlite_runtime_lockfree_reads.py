"""B3: Lock-free WAL reads and slimmed steady-state locks for ObservationIndex, GuidancePendingIndex, and GatewayHistoryLedger."""
from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import guidance_pending_index as guidance_module
from agent_py_agent.agent.conversation import observation_index as observation_module
from agent_py_agent.agent.conversation.observation_index import ObservationIndexIncomplete
from agent_py_agent.agent.gateway_parts import history_ledger as history_module
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.runtime_db import recovery_guard


def _retire_parked(path: Path) -> None:
    recovery_guard.retire_parked_runtime_connections(path)


def _trace_sqlite(monkeypatch, target_name: str):
    statements: list[tuple[str, str]] = []
    real_connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        address = str(args[0]) if args else str(kwargs.get("database", ""))
        if target_name in address:
            conn.set_trace_callback(lambda sql, addr=address: statements.append((addr, sql)))
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    return statements


def _spy_file_locks(monkeypatch, *modules):
    calls: list[Path] = []
    real_lock = locked_json_path

    @contextmanager
    def counted(path, *args, **kwargs):
        calls.append(Path(path))
        with real_lock(path, *args, **kwargs) as guard:
            yield guard

    for module in modules:
        monkeypatch.setattr(module, "locked_json_path", counted)
    return calls


def _assert_readonly_statements(statements: list[tuple[str, str]]) -> None:
    assert statements, "expected traced read-only SQL statements"
    for _addr, sql in statements:
        upper = sql.lstrip().upper()
        assert not upper.startswith(("COMMIT", "BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP")), sql
        assert "SYNCHRONOUS=FULL" not in upper, sql


@pytest.mark.parametrize("wal_mode", ["warm", "cold"])
def test_observation_index_reads_and_maintenance_are_lockfree_and_no_commit(tmp_path, monkeypatch, wal_mode):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create()
    event = store.observations.append({"thread_id": thread.thread_id, "requires_main_agent": True})
    acked = store.observations.append({"thread_id": thread.thread_id, "requires_main_agent": True})
    index = store.observations._index
    index.ack([acked.observation_id], 10.0)
    assert [row.observation_id for row in index.pending(20)] == [event.observation_id]

    if wal_mode == "cold":
        _retire_parked(index.path)
        assert not Path(f"{index.path}-wal").exists()
        assert not Path(f"{index.path}-shm").exists()

    keeper = None
    if wal_mode == "warm":
        keeper = sqlite3.connect(index.path)
        keeper.execute("SELECT 1 FROM meta").fetchone()
        _retire_parked(index.path)

    try:
        lock_calls = _spy_file_locks(monkeypatch, observation_module)
        statements = _trace_sqlite(monkeypatch, index.path.name)

        assert [row.observation_id for row in index.pending(20)] == [event.observation_id]
        assert [row.observation_id for row in index.pending(20, thread_id=thread.thread_id)] == [event.observation_id]
        page, cursor = index.planning_pending_page(10)
        assert [row.observation_id for row in page] == [event.observation_id]
        assert cursor is None
        assert index.handled([acked.observation_id, "missing"]) == {acked.observation_id: 10.0}
        assert index.maintenance()["coverage"] == "complete"

        assert [p for p in lock_calls if p == index.path] == []
        _assert_readonly_statements(statements)
    finally:
        if keeper is not None:
            keeper.close()
        _retire_parked(index.path)


def test_observation_index_concurrent_reads_finish_while_file_lock_held(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create()
    event = store.observations.append({"thread_id": thread.thread_id, "requires_main_agent": True})
    index = store.observations._index
    assert [row.observation_id for row in index.pending(20)] == [event.observation_id]

    held, release, start, holder_done = (threading.Event() for _ in range(4))

    def hold_lock():
        try:
            with locked_json_path(index.path):
                held.set()
                assert release.wait(timeout=15)
        finally:
            holder_done.set()

    def reader():
        assert start.wait(timeout=5)
        for _ in range(10):
            assert [row.observation_id for row in index.pending(20)] == [event.observation_id]
            page, _ = index.planning_pending_page(10)
            assert [row.observation_id for row in page] == [event.observation_id]
            assert index.maintenance()["coverage"] == "complete"

    try:
        with ThreadPoolExecutor(max_workers=17) as pool:
            holder = pool.submit(hold_lock)
            try:
                assert held.wait(timeout=5)
                readers = [pool.submit(reader) for _ in range(16)]
                start.set()
                for future in readers:
                    future.result(timeout=10)
                assert not holder_done.is_set()
            finally:
                release.set()
                holder.result(timeout=5)
    finally:
        _retire_parked(index.path)


def test_observation_index_deleted_db_rebuilds_and_multithread_rw_concurrency(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create()
    first = store.observations.append({"thread_id": thread.thread_id, "requires_main_agent": True})
    second = store.observations.append({"thread_id": thread.thread_id, "requires_main_agent": True})
    index = store.observations._index
    index.ack([first.observation_id], 5.0)
    assert [row.observation_id for row in index.pending(20)] == [second.observation_id]

    _retire_parked(index.path)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{index.path}{suffix}").unlink(missing_ok=True)

    assert [row.observation_id for row in index.pending(20)] == [second.observation_id]
    assert index.handled([first.observation_id]) == {first.observation_id: 5.0}

    stop = threading.Event()
    created_ids: list[str] = []
    created_lock = threading.Lock()

    def writer(worker_id: int):
        for i in range(6):
            ev = store.observations.append({"thread_id": thread.thread_id, "requires_main_agent": True})
            with created_lock:
                created_ids.append(ev.observation_id)
            if i % 2 == 0:
                index.ack([ev.observation_id], 20.0 + worker_id)

    def reader():
        while not stop.is_set():
            try:
                index.pending(20, thread_id=thread.thread_id)
                index.planning_pending_page(10)
                index.handled([first.observation_id])
                index.maintenance()
            except ObservationIndexIncomplete:
                continue

    try:
        with ThreadPoolExecutor(max_workers=10) as pool:
            readers = [pool.submit(reader) for _ in range(6)]
            writers = [pool.submit(writer, i) for i in range(4)]
            for f in writers:
                f.result(timeout=15)
            stop.set()
            for f in readers:
                f.result(timeout=15)
        assert len(created_ids) == 24
    finally:
        _retire_parked(index.path)


@pytest.mark.parametrize("wal_mode", ["warm", "cold"])
def test_guidance_pending_index_rows_and_queries_are_lockfree_and_no_commit(tmp_path, monkeypatch, wal_mode):
    store = ConversationStore(tmp_path / "conversations")
    entry = store.guidance.append({"target_type": "thread", "target_id": "target-1", "message": "hello"})
    delivered_entry = store.guidance.append({"target_type": "thread", "target_id": "target-1", "message": "done"})
    index = store.guidance.ledger.pending_index()
    index.mark_delivered([delivered_entry.guidance_id], 12.0)

    rows, errors = index.rows("thread", "target-1", 20, False)
    assert [row["id"] for row in rows] == [entry.guidance_id]
    assert errors == []

    if wal_mode == "cold":
        _retire_parked(index.path)
        assert not Path(f"{index.path}-wal").exists()
        assert not Path(f"{index.path}-shm").exists()

    keeper = None
    if wal_mode == "warm":
        keeper = sqlite3.connect(index.path)
        keeper.execute("SELECT 1 FROM meta").fetchone()
        _retire_parked(index.path)

    try:
        lock_calls = _spy_file_locks(monkeypatch, guidance_module, observation_module)
        statements = _trace_sqlite(monkeypatch, index.path.name)

        pending_rows, pending_errors = index.rows("thread", "target-1", 20, False)
        assert [row["id"] for row in pending_rows] == [entry.guidance_id]
        assert pending_errors == []

        all_rows, all_errors = index.rows("thread", "target-1", 20, True)
        assert [row["id"] for row in all_rows] == [entry.guidance_id, delivered_entry.guidance_id]
        assert all_errors == []

        assert index.pending_presence("thread", "target-1") is True
        assert index.has_pending("thread", "target-1") is True
        assert [row["id"] for row in index.list_pending("thread", "target-1")] == [entry.guidance_id]
        assert index.delivered_many([delivered_entry.guidance_id, entry.guidance_id]) == {
            delivered_entry.guidance_id: 12.0,
        }
        assert index.all_delivered() == {delivered_entry.guidance_id: 12.0}

        assert [p for p in lock_calls if p == index.path] == []
        _assert_readonly_statements(statements)
    finally:
        if keeper is not None:
            keeper.close()
        _retire_parked(index.path)


def test_guidance_pending_index_concurrent_reads_finish_while_file_lock_held(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    entry = store.guidance.append({"target_type": "thread", "target_id": "target-1", "message": "hello"})
    index = store.guidance.ledger.pending_index()
    assert [row["id"] for row in index.rows("thread", "target-1", 20, False)[0]] == [entry.guidance_id]

    held, release, start, holder_done = (threading.Event() for _ in range(4))

    def hold_lock():
        try:
            with locked_json_path(index.path):
                held.set()
                assert release.wait(timeout=15)
        finally:
            holder_done.set()

    def reader():
        assert start.wait(timeout=5)
        for _ in range(10):
            rows, errors = index.rows("thread", "target-1", 20, False)
            assert [row["id"] for row in rows] == [entry.guidance_id]
            assert errors == []
            assert index.pending_presence("thread", "target-1") is True
            assert index.has_pending("thread", "target-1") is True
            assert [row["id"] for row in index.list_pending("thread", "target-1")] == [entry.guidance_id]

    try:
        with ThreadPoolExecutor(max_workers=17) as pool:
            holder = pool.submit(hold_lock)
            try:
                assert held.wait(timeout=5)
                readers = [pool.submit(reader) for _ in range(16)]
                start.set()
                for future in readers:
                    future.result(timeout=10)
                assert not holder_done.is_set()
            finally:
                release.set()
                holder.result(timeout=5)
    finally:
        _retire_parked(index.path)


def test_guidance_pending_index_deleted_db_rebuilds_and_multithread_rw_concurrency(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    first = store.guidance.append({"target_type": "thread", "target_id": "target-rw", "message": "one"})
    second = store.guidance.append({"target_type": "thread", "target_id": "target-rw", "message": "two"})
    index = store.guidance.ledger.pending_index()
    index.mark_delivered([first.guidance_id], 7.5)
    assert [row["id"] for row in index.rows("thread", "target-rw", 20, False)[0]] == [second.guidance_id]

    _retire_parked(index.path)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{index.path}{suffix}").unlink(missing_ok=True)

    rows, errors = index.rows("thread", "target-rw", 20, False)
    assert [row["id"] for row in rows] == [second.guidance_id]
    assert errors == []
    assert index.delivered_many([first.guidance_id]) == {first.guidance_id: 7.5}

    stop = threading.Event()
    written_ids: list[str] = []
    written_lock = threading.Lock()

    def writer(worker_id: int):
        for i in range(6):
            item = store.guidance.append({"target_type": "thread", "target_id": "target-rw", "message": f"m-{worker_id}-{i}"})
            with written_lock:
                written_ids.append(item.guidance_id)
            if i % 2 == 0:
                index.mark_delivered([item.guidance_id], 30.0 + worker_id)

    def reader():
        while not stop.is_set():
            index.rows("thread", "target-rw", 20, False)
            index.pending_presence("thread", "target-rw")
            index.has_pending("thread", "target-rw")
            index.list_pending("thread", "target-rw")
            index.delivered_many([first.guidance_id])

    try:
        with ThreadPoolExecutor(max_workers=10) as pool:
            readers = [pool.submit(reader) for _ in range(6)]
            writers = [pool.submit(writer, i) for i in range(4)]
            for f in writers:
                f.result(timeout=15)
            stop.set()
            for f in readers:
                f.result(timeout=15)
        assert len(written_ids) == 24
    finally:
        _retire_parked(index.path)


@pytest.mark.parametrize("wal_mode", ["warm", "cold"])
def test_history_ledger_reads_are_lockfree_and_steady_connections_skip_file_lock(tmp_path, monkeypatch, wal_mode):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create()
    store.messages.append({
        "thread_id": thread.thread_id,
        "role": "user",
        "content": "hello",
        "metadata": {"gateway_request_id": "req-1"},
    })
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        assert ledger.catch_up(conn, thread.thread_id)

    if wal_mode == "cold":
        _retire_parked(ledger.path)
        assert not Path(f"{ledger.path}-wal").exists()
        assert not Path(f"{ledger.path}-shm").exists()

    keeper = None
    if wal_mode == "warm":
        keeper = sqlite3.connect(ledger.path)
        keeper.execute("SELECT 1 FROM coverage").fetchone()

    try:
        lock_calls = _spy_file_locks(monkeypatch, history_module)
        statements = _trace_sqlite(monkeypatch, ledger.path.name)

        with ledger.read_connection() as conn:
            assert conn is not None
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
            assert ledger.matches(
                conn, thread.thread_id, role="user", request_id="req-1",
                channel_message_id="", assistant_part_id="",
            )

        with ledger.connection(read_only=True) as conn:
            assert conn is not None
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
            assert conn.execute("SELECT cursor FROM coverage WHERE thread=?", (thread.thread_id,)).fetchone() is not None

        assert [p for p in lock_calls if p == ledger.path] == []
        _assert_readonly_statements(statements)

        statements.clear()
        with ledger.connection() as conn:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
            assert ledger.catch_up(conn, thread.thread_id) is True

        assert [p for p in lock_calls if p == ledger.path] == []
        assert not any(
            sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
            for _addr, sql in statements
        ), "no-op catch_up should not emit writes"
    finally:
        if keeper is not None:
            keeper.close()
        _retire_parked(ledger.path)


def test_history_ledger_concurrent_reads_finish_while_file_lock_held(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create()
    store.messages.append({
        "thread_id": thread.thread_id,
        "role": "user",
        "content": "hello",
        "metadata": {"gateway_request_id": "req-1"},
    })
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        assert ledger.catch_up(conn, thread.thread_id)

    held, release, start, holder_done = (threading.Event() for _ in range(4))

    def hold_lock():
        try:
            with locked_json_path(ledger.path):
                held.set()
                assert release.wait(timeout=15)
        finally:
            holder_done.set()

    def reader():
        assert start.wait(timeout=5)
        for _ in range(10):
            with ledger.read_connection() as conn:
                assert conn is not None
                assert ledger.matches(
                    conn, thread.thread_id, role="user", request_id="req-1",
                    channel_message_id="", assistant_part_id="",
                )
            with ledger.connection() as conn:
                assert ledger.append_index_ready(conn, thread.thread_id)

    try:
        with ThreadPoolExecutor(max_workers=17) as pool:
            holder = pool.submit(hold_lock)
            try:
                assert held.wait(timeout=5)
                readers = [pool.submit(reader) for _ in range(16)]
                start.set()
                for future in readers:
                    future.result(timeout=10)
                assert not holder_done.is_set()
            finally:
                release.set()
                holder.result(timeout=5)
    finally:
        _retire_parked(ledger.path)


def test_history_ledger_deleted_db_rebuilds_and_multithread_rw_concurrency(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    threads = [store.threads.create().thread_id for _ in range(4)]
    for idx, tid in enumerate(threads):
        store.messages.append({
            "thread_id": tid,
            "role": "user",
            "content": f"msg-{idx}",
            "metadata": {"gateway_request_id": f"req-{idx}"},
        })
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        for tid in threads:
            assert ledger.catch_up(conn, tid)

    _retire_parked(ledger.path)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{ledger.path}{suffix}").unlink(missing_ok=True)

    with ledger.read_connection() as conn:
        assert conn is None

    with ledger.connection() as conn:
        for tid in threads:
            assert ledger.catch_up(conn, tid)

    stop = threading.Event()

    def writer(worker_id: int):
        tid = threads[worker_id]
        for i in range(6):
            store.messages.append({
                "thread_id": tid,
                "role": "assistant",
                "content": f"reply-{worker_id}-{i}",
                "metadata": {"gateway_request_id": f"req-{worker_id}-{i}"},
            })
            with ledger.connection() as conn:
                assert ledger.catch_up(conn, tid)

    def reader():
        while not stop.is_set():
            with ledger.read_connection() as conn:
                if conn is not None:
                    for idx, tid in enumerate(threads):
                        ledger.matches(
                            conn, tid, role="user", request_id=f"req-{idx}",
                            channel_message_id="", assistant_part_id="",
                        )

    try:
        with ThreadPoolExecutor(max_workers=10) as pool:
            readers = [pool.submit(reader) for _ in range(6)]
            writers = [pool.submit(writer, i) for i in range(4)]
            for f in writers:
                f.result(timeout=15)
            stop.set()
            for f in readers:
                f.result(timeout=15)
        with ledger.read_connection() as conn:
            assert conn is not None
            for worker_id, tid in enumerate(threads):
                assert ledger.matches(
                    conn, tid, role="assistant", request_id=f"req-{worker_id}-5",
                    channel_message_id="", assistant_part_id="final",
                )
    finally:
        _retire_parked(ledger.path)
