"""B3: Lock-free WAL reads and slimmed steady-state locks for ObservationIndex, GuidancePendingIndex, and GatewayHistoryLedger."""
from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import guidance_pending_index as guidance_module
from agent_py_agent.agent.conversation import observation_index as observation_module
from agent_py_agent.agent.conversation.observation_index import ObservationIndexIncomplete
from agent_py_agent.agent.gateway_parts import history_ledger as history_module
from agent_py_agent.agent.gateway_parts.history_ledger import (
    GatewayHistoryLedger,
    HistoryLedgerChanged,
)
from agent_py_agent.agent.runtime_db import recovery_guard


def _retire_parked(path: Path) -> None:
    recovery_guard.retire_parked_runtime_connections(path)


def _prepare_cold_wal(path: Path) -> None:
    # 读/写连接独立停放，若最后关闭的是只读连接，不能保证 WAL 已回写。
    # 只在测量前让可写连接最后正常关闭；不删侧车、不改读路径或关锁。
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("SELECT 1 FROM meta LIMIT 1").fetchone()
        _retire_parked(path)
    assert not Path(f"{path}-wal").exists()
    assert not Path(f"{path}-shm").exists()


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


# LLM: 自由线程下 16 个读者真并行，同时 try-lock 安装槽时总有人失败；已安装的 inode 不能因此被当成"安装进行中"
#   退回持文件锁的写路径（CI 3.14t 上两条并发读用例因此卡在文件锁上 10 秒超时）。这里确定性地占住槽来复现。
# 函数用途: 已安装投影的只读快路不依赖安装槽，槽被别的读者占着时仍借出只读连接。
def test_installed_projection_read_does_not_need_the_schema_slot(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create()
    event = store.observations.append({"thread_id": thread.thread_id, "requires_main_agent": True})
    index = store.observations._index
    try:
        assert [row.observation_id for row in index.pending(20)] == [event.observation_id]
        with observation_module._schema_slot(index.path, True, None) as acquired:
            assert acquired
            with index._read_connection(blocking=False) as conn:
                assert conn is not None
            assert [row.observation_id for row in index.pending(20)] == [event.observation_id]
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
        _prepare_cold_wal(index.path)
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
            while True:
                try:
                    with ledger.read_connection() as conn:
                        assert conn is not None
                        assert ledger.matches(
                            conn, thread.thread_id, role="user", request_id="req-1",
                            channel_message_id="", assistant_part_id="",
                        )
                    break
                except HistoryLedgerChanged:
                    continue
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
            try:
                with ledger.read_connection() as conn:
                    if conn is not None:
                        for idx, tid in enumerate(threads):
                            ledger.matches(
                                conn, tid, role="user", request_id=f"req-{idx}",
                                channel_message_id="", assistant_part_id="",
                            )
            except HistoryLedgerChanged:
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
        with ledger.read_connection() as conn:
            assert conn is not None
            for worker_id, tid in enumerate(threads):
                assert ledger.matches(
                    conn, tid, role="assistant", request_id=f"req-{worker_id}-5",
                    channel_message_id="", assistant_part_id="final",
                )
    finally:
        _retire_parked(ledger.path)


@pytest.mark.parametrize("kind", ["observation", "guidance"])
@pytest.mark.parametrize("transition", ["cold_to_cold", "cold_to_warm", "warm_close_writer"])
def test_cold_wal_batch_lookup_rejects_split_snapshot_and_retries(tmp_path, monkeypatch, kind, transition):
    store = ConversationStore(tmp_path / "conversations")
    index = store.guidance.ledger.pending_index() if kind == "guidance" else store.observations._index
    write = index.mark_delivered if kind == "guidance" else index.ack
    read = index.delivered_many if kind == "guidance" else index.handled

    filler = [f"k-{i:04d}" for i in range(600)]
    write(filler, 10.0)
    if kind == "guidance":
        read([filler[0]])
    _prepare_cold_wal(index.path)

    keeper = None
    if transition == "warm_close_writer":
        keeper = sqlite3.connect(index.path, check_same_thread=False)
        keeper.execute("SELECT 1 FROM meta").fetchone()

    a, b = "k-0001-x", "k-0599-x"
    begin = threading.Event()
    done = threading.Event()
    writer_errors: list[str] = []

    def writer():
        nonlocal keeper
        if not begin.wait(timeout=10):
            return
        try:
            write([a, b], 20.0)
            if transition == "cold_to_cold":
                _retire_parked(index.path)
            elif transition == "warm_close_writer":
                if keeper is not None:
                    keeper.close()
                    keeper = None
                _retire_parked(index.path)
            # For cold_to_warm, keep the parked writer connection open so -wal/-shm remain present.
        except BaseException as exc:
            writer_errors.append(repr(exc))
        finally:
            done.set()

    orig_lookup = index._lookup

    def observed_lookup(conn, keys):
        def trace(sql):
            if "SELECT at FROM acks" in sql and b in sql and threading.current_thread() is threading.main_thread():
                begin.set()
                done.wait(timeout=10)

        conn.set_trace_callback(trace)
        try:
            return orig_lookup(conn, keys)
        finally:
            conn.set_trace_callback(None)

    main_lock_calls: list[Path] = []
    real_lock = locked_json_path

    @contextmanager
    def spy_main_lock(path, *args, **kwargs):
        if threading.current_thread() is threading.main_thread():
            main_lock_calls.append(Path(path))
        with real_lock(path, *args, **kwargs) as guard:
            yield guard

    worker = threading.Thread(target=writer)
    worker.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(observation_module, "locked_json_path", spy_main_lock)
            mp.setattr(guidance_module, "locked_json_path", spy_main_lock)
            mp.setattr(index, "_lookup", observed_lookup)
            mid_result = read([a, b])
        worker.join(timeout=10)
        assert not writer_errors
        assert done.is_set()
        if transition == "warm_close_writer":
            # Warm WAL native snapshot stays consistent ({}), and subsequent read sees committed {a, b}.
            assert mid_result == {}
        else:
            # Cold WAL must never return a half-batch ({b: 20.0}); retry returns full committed {a, b}.
            assert mid_result == {a: 20.0, b: 20.0}
        assert read([a, b]) == {a: 20.0, b: 20.0}
        assert [p for p in main_lock_calls if p == index.path] == []
    finally:
        if keeper is not None:
            keeper.close()
        _retire_parked(index.path)


@pytest.mark.parametrize("transition", ["cold_to_cold", "cold_to_warm", "warm_close_writer"])
def test_history_ledger_cold_read_detects_split_snapshot_and_retries_same_generation(tmp_path, transition):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create().thread_id
    args = dict(role="user", request_id="h-second", channel_message_id="", assistant_part_id="")
    ledger = GatewayHistoryLedger(store)
    store.messages.append({"thread_id": thread, "role": "user", "content": "1", "metadata": {"gateway_request_id": "h-first"}})
    with ledger.connection() as db:
        assert ledger.catch_up(db, thread)
    _retire_parked(ledger.path)

    keeper = None
    if transition == "warm_close_writer":
        keeper = sqlite3.connect(ledger.path)
        keeper.execute("SELECT 1 FROM coverage").fetchone()

    try:
        def run_once():
            with ledger.read_connection() as rd:
                assert rd is not None
                first = rd.execute("SELECT cursor FROM coverage WHERE thread=?", (thread,)).fetchone()[0]
                if not ledger.matches(rd, thread, **args):
                    store.messages.append({
                        "thread_id": thread, "role": "user", "content": "2",
                        "metadata": {"gateway_request_id": "h-second"},
                    })
                    with ledger.connection() as wr:
                        assert ledger.catch_up(wr, thread)
                    if transition == "cold_to_cold":
                        _retire_parked(ledger.path)
                    elif transition == "warm_close_writer":
                        nonlocal keeper
                        if keeper is not None:
                            keeper.close()
                            keeper = None
                        _retire_parked(ledger.path)
                new_known = ledger.matches(rd, thread, **args)
                same = rd.execute("SELECT cursor FROM coverage WHERE thread=?", (thread,)).fetchone()[0]
                return first, same, new_known

        if transition == "warm_close_writer":
            first, same, new_known = run_once()
            assert same == first
            assert new_known is False
        else:
            with pytest.raises(HistoryLedgerChanged):
                run_once()
            first, same, new_known = run_once()
            assert same == first
            assert new_known is True
    finally:
        if keeper is not None:
            keeper.close()
        _retire_parked(ledger.path)


def test_cold_wal_unchanged_reads_write_no_sidecars_and_deadline_closes_cleanly(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create().thread_id
    obs = store.observations._index
    obs.ack(["obs-1"], 10.0)
    assert obs.pending(20) == []
    assert obs.maintenance()["coverage"] == "complete"
    _prepare_cold_wal(obs.path)

    guid = store.guidance.ledger.pending_index()
    guid.mark_delivered(["g-1"], 10.0)
    assert guid.rows("thread", "target", 20, False) == ([], [])
    _prepare_cold_wal(guid.path)

    ledger = GatewayHistoryLedger(store)
    store.messages.append({"thread_id": thread, "role": "user", "content": "hi", "metadata": {"gateway_request_id": "r1"}})
    with ledger.connection() as db:
        assert ledger.catch_up(db, thread)
    _retire_parked(ledger.path)

    for p in (obs.path, guid.path, ledger.path):
        assert not Path(f"{p}-wal").exists()
        assert not Path(f"{p}-shm").exists()
        assert not Path(f"{p}-journal").exists()

    assert obs.handled(["obs-1", "missing"]) == {"obs-1": 10.0}
    assert obs.maintenance()["coverage"] == "complete"
    assert guid.delivered_many(["g-1", "missing"]) == {"g-1": 10.0}
    assert guid.pending_presence("thread", "target") is False
    with ledger.read_connection() as conn:
        assert conn is not None
        assert ledger.matches(conn, thread, role="user", request_id="r1", channel_message_id="", assistant_part_id="")

    for p in (obs.path, guid.path, ledger.path):
        assert not Path(f"{p}-wal").exists()
        assert not Path(f"{p}-shm").exists()
        assert not Path(f"{p}-journal").exists()

    # Deadline expiry during cold read closes connection cleanly and raises BlockingIOError.
    with pytest.raises(BlockingIOError, match="budget expired"):
        with obs._read_connection(deadline=time.monotonic() - 1.0):
            pytest.fail("expired deadline must fail before yielding")

    leaked_conn = None
    with pytest.raises(BlockingIOError, match="budget expired"):
        with guid._read_connection(deadline=time.monotonic() + 0.05) as conn:
            leaked_conn = conn
            assert leaked_conn is not None
            time.sleep(0.08)
    assert leaked_conn is not None
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        leaked_conn.execute("SELECT 1")


def test_cold_snapshot_change_does_not_poison_quiet_cache(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create().thread_id
    obs = store.observations._index
    obs.ack(["seed"], 10.0)
    assert obs.maintenance()["coverage"] == "complete"
    obs._quiet = None
    _retire_parked(obs.path)

    orig_candidates = obs._candidates
    triggered = threading.Event()
    done = threading.Event()

    def raced_candidates(conn, limit, wake=None, thread_id=None, *, after=None):
        rows = orig_candidates(conn, limit, wake, thread_id, after=after)
        if not triggered.is_set():
            triggered.set()

            def publish():
                store.observations.append({"thread_id": thread, "requires_main_agent": True})
                obs.ack(["other"], 15.0)
                _retire_parked(obs.path)
                done.set()

            t = threading.Thread(target=publish)
            t.start()
            assert done.wait(timeout=10)
            t.join(timeout=10)
        return rows

    with monkeypatch.context() as mp:
        mp.setattr(obs, "_candidates", raced_candidates)
        items = obs.pending(20)
    assert obs._quiet is None or len(items) == 1
    assert len(obs.pending(20)) == 1
