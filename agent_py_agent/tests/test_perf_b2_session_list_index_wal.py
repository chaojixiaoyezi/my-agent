"""B2 回归与压测：SessionListIndex 默认 WAL、无锁只读快路、写路径去锁争用与并发安全。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import session_list_index as sli_mod
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.conversation.store_layout import ConversationStorage
from agent_py_agent.agent.conversation.store_threads import ThreadStore
from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex
from agent_py_agent.agent.io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget


def _json_reader(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return {}, {"code": "READ_ERROR", "detail": str(exc)}


def _seed_tasks(root: Path, count: int, *, thread_id: str = "th-main") -> None:
    root.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        payload = {
            "task_id": f"task-{idx:04d}",
            "target_thread_id": thread_id,
            "created_at": float(idx + 1),
            "metadata": {"result_artifacts": [{"artifact_id": f"art-{idx:04d}"}]},
        }
        (root / f"task-{idx:04d}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_wal_mode_pragmas_and_legacy_delete_migration(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    _seed_tasks(root, 6)
    index = SessionListIndex(root, kind="session_task", reader=_json_reader)

    # 1) Cold initialization and refresh_page(projection_page=True) both stay in WAL mode.
    page = index.page(limit=10)
    assert page["coverage"] == "complete"
    assert len(page["items"]) == 6

    budget = RetentionScanBudget(128, 1024 * 1024, time.monotonic() + 5)
    assert index.refresh_page(budget=budget)["coverage"] == "complete"

    with closing(sqlite3.connect(index.path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    with index._connection() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        # synchronous=NORMAL -> 1
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == SQLITE_JOURNAL_SIZE_LIMIT_BYTES

    # 2) Legacy DELETE-mode database migrates cleanly to WAL on first writable access.
    with closing(sqlite3.connect(index.path)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() == "delete"
    assert index.path.read_bytes()[18:20] == b"\x01\x01"

    warm = index.page(limit=10)
    assert warm["coverage"] == "complete"
    assert len(warm["items"]) == 6
    with closing(sqlite3.connect(index.path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_steady_state_reads_never_acquire_file_lock_or_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "tasks"
    _seed_tasks(root, 8)
    index = SessionListIndex(root, kind="session_task", reader=_json_reader)
    assert index.page(limit=10)["coverage"] == "complete"
    assert index.artifact_tasks("art-0001")["coverage"] == "complete"
    epoch, head, changes = index.task_change_page("", 0, limit=10)
    assert changes == []

    lock_calls: list[Path] = []
    real_lock = sli_mod.locked_json_path

    @contextmanager
    def spy_lock(path, *args, **kwargs):
        lock_calls.append(Path(path))
        with real_lock(path, *args, **kwargs) as handle:
            yield handle

    monkeypatch.setattr(sli_mod, "locked_json_path", spy_lock)

    commits: list[int] = []
    seen_query_only: list[int] = []
    seen_sql: list[str] = []
    real_connect = sqlite3.connect

    class SpyConnection(sli_mod.sqlite_scope.TrackedSQLiteConnection):
        def commit(self):
            commits.append(1)
            return super().commit()

    def spy_connect(*args, **kwargs):
        kwargs["factory"] = SpyConnection
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(seen_sql.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", spy_connect)

    # Inside a connection scope, steady-state reads should reuse one read-only connection cleanly.
    with sqlite_connection_scope(True):
        for _ in range(4):
            res = index.page(limit=5, filter_key="th-main")
            assert res["coverage"] == "complete" and len(res["items"]) == 5
            batched = index.first_pages(["th-main", "other"], limit=5)
            assert batched["th-main"]["coverage"] == "complete"
            cur_epoch, cur_head, delta = index.task_change_page(epoch, head, limit=10)
            assert (cur_epoch, cur_head, delta) == (epoch, head, [])
            art = index.artifact_tasks("art-0001")
            assert art["coverage"] == "complete" and len(art["items"]) == 1
        with index._connection(read_only=True) as ro_conn:
            assert ro_conn is not None
            seen_query_only.append(ro_conn.execute("PRAGMA query_only").fetchone()[0])

    assert lock_calls == []
    assert commits == []
    assert seen_query_only == [1]
    assert not any("INSERT OR IGNORE INTO meta" in sql for sql in seen_sql)
    assert not any("PRAGMA JOURNAL_MODE=WAL" in sql.upper() for sql in seen_sql)


def test_concurrent_readers_unblocked_while_file_lock_held(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    _seed_tasks(root, 12)
    index = SessionListIndex(root, kind="session_task", reader=_json_reader)
    assert index.page(limit=10)["coverage"] == "complete"
    epoch, head, _ = index.task_change_page("", 0, limit=10)

    gate_entered = threading.Event()
    release_gate = threading.Event()

    def hold_file_lock() -> None:
        with sli_mod.locked_json_path(index.path):
            gate_entered.set()
            assert release_gate.wait(5.0)

    holder = threading.Thread(target=hold_file_lock)
    holder.start()
    try:
        assert gate_entered.wait(5.0)
        barrier = threading.Barrier(8)

        def reader_job(worker_id: int):
            barrier.wait(timeout=5.0)
            p = index.page(limit=5, filter_key="th-main")
            fp = index.first_pages(["th-main"], limit=5)
            tc = index.task_change_page(epoch, head, limit=5)
            return len(p["items"]), len(fp["th-main"]["items"]), tc[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(reader_job, range(8), timeout=5.0))
        assert results == [(5, 5, epoch)] * 8
    finally:
        release_gate.set()
        holder.join(5.0)
        assert not holder.is_alive()


def test_publish_noop_and_display_sync_skip_redundant_revision_bump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads = ThreadStore(ConversationStorage(tmp_path / "conversations"))
    thread = ConversationThread(
        canonical_user_id="u1",
        thread_id="thread-display",
        title="hello",
        updated_at=100.0,
        created_at=100.0,
    )
    threads.write(thread)
    index = ThreadReadIndex(threads)
    path = threads.storage.thread_path(thread.thread_id)
    assert index.page(limit=10)["coverage"] == "complete"

    with index._connection() as conn:
        rev0 = int(index._meta(conn, "revision", "0"))
        stamp0 = conn.execute("SELECT stamp FROM entries WHERE path=?", (path.name,)).fetchone()[0]

    # 1) Exact same stamp publish: zero commits and zero revision bump.
    commits: list[int] = []
    real_connect = sqlite3.connect

    class SpyCommitConnection(sli_mod.sqlite_scope.TrackedSQLiteConnection):
        def commit(self):
            commits.append(1)
            return super().commit()

    def spy_connect(*args, **kwargs):
        kwargs["factory"] = SpyCommitConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy_connect)
    with sqlite_connection_scope(True):
        index.publish(path)
    assert commits == []

    # 2) Display-only metadata update (updated_at & workspace_root preserved, healthy, file stamp changed):
    #    skips SQLite write transactions/DML completely (even under concurrent BEGIN IMMEDIATE),
    #    keeps revision unchanged, and subsequent read stays accurate.
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["metadata"] = {"context_usage": {"tokens": 42}}
    path.write_text(json.dumps(raw), encoding="utf-8")
    with closing(real_connect(index.path, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            index.publish(path)
        finally:
            writer.rollback()
    assert commits == []

    monkeypatch.undo()
    with index._connection() as conn:
        rev1 = int(index._meta(conn, "revision", "0"))
        stamp1 = conn.execute("SELECT stamp FROM entries WHERE path=?", (path.name,)).fetchone()[0]

    assert rev1 == rev0
    assert stamp1 == stamp0
    report_rows, report_errors = index.report(limit=10)
    assert not report_errors
    assert [row.thread_id for row in report_rows] == ["thread-display"]


def test_concurrent_readers_and_writers_stress_and_fd_bounds(tmp_path: Path) -> None:
    threads = ThreadStore(ConversationStorage(tmp_path / "conversations"))
    for i in range(16):
        threads.write(
            ConversationThread(
                canonical_user_id="u1",
                thread_id=f"thread-{i:03d}",
                updated_at=float(i + 1),
                created_at=float(i + 1),
            )
        )
    index = ThreadReadIndex(threads)
    assert index.page(limit=10)["coverage"] == "complete"

    before_fds = len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else None
    errors: list[BaseException] = []
    barrier = threading.Barrier(12)

    def writer(worker_id: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            path = threads.storage.thread_path(f"thread-{worker_id:03d}")
            with sqlite_connection_scope(True):
                for step in range(12):
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    raw["metadata"] = {"step": step}
                    if step % 3 == 0:
                        raw["updated_at"] = float(100 + step)
                    path.write_text(json.dumps(raw), encoding="utf-8")
                    index.publish(path)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader(worker_id: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            for step in range(20):
                if step % 2 == 0:
                    page = index.page(limit=5)
                    assert isinstance(page["items"], list)
                else:
                    with sqlite_connection_scope(True):
                        fp = index.first_pages([""], limit=5)
                        assert isinstance(fp[""]["items"], list)
                        rows, _ = index.report(limit=5)
                        assert len(rows) <= 5
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    workers = [threading.Thread(target=writer, args=(i,)) for i in range(4)] + [
        threading.Thread(target=reader, args=(i,)) for i in range(8)
    ]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=30.0)
        assert not w.is_alive()

    assert errors == []
    if before_fds is not None:
        after_fds = len(os.listdir("/dev/fd"))
        assert after_fds <= before_fds + 2, f"FD leak detected: before={before_fds}, after={after_fds}"


def test_delete_and_corrupt_db_auto_heals_with_wal(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    _seed_tasks(root, 5)
    index = SessionListIndex(root, kind="session_task", reader=_json_reader)
    assert index.page(limit=10)["coverage"] == "complete"

    # 1) Unlink DB and sidecars -> auto-heals cleanly into WAL mode.
    for suffix in ("", "-wal", "-shm"):
        Path(f"{index.path}{suffix}").unlink(missing_ok=True)
    rebuilt = index.page(limit=10)
    assert rebuilt["coverage"] == "complete"
    assert len(rebuilt["items"]) == 5
    with closing(sqlite3.connect(index.path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    # 2) Corrupt DB bytes -> read-only path yields None and write recovery rebuilds in WAL mode.
    index.path.write_bytes(b"corrupted-projection-header")
    healed = index.page(limit=10)
    assert healed["coverage"] == "complete"
    assert len(healed["items"]) == 5
    with closing(sqlite3.connect(index.path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_public_list_report_and_noop_publish_unblocked_by_writer(tmp_path: Path) -> None:
    threads = ThreadStore(ConversationStorage(tmp_path / "conversations"))
    t1 = threads.create(canonical_user_id="u1", title="one")
    t2 = threads.create(canonical_user_id="u1", title="two")
    index = ThreadReadIndex(threads)
    assert index.page(limit=10)["coverage"] == "complete"
    path = threads.storage.thread_path(t2.thread_id)

    with closing(sqlite3.connect(index.path, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            listed, errors = threads.list_report(limit=10)
            assert not errors
            assert [row.thread_id for row in listed] == [t1.thread_id, t2.thread_id]
            # Out-of-scope exact no-op publish must succeed without SQLITE_BUSY.
            index.publish(path)
        finally:
            writer.rollback()


def test_display_only_probe_skips_healthy_metadata_change_but_detects_sort_and_corrupt(tmp_path: Path) -> None:
    threads = ThreadStore(ConversationStorage(tmp_path / "conversations"))
    t1 = threads.create(canonical_user_id="u1", title="one")
    t2 = threads.create(canonical_user_id="u1", title="two")
    index = ThreadReadIndex(threads)
    assert index.page(limit=10)["coverage"] == "complete"
    p1 = threads.storage.thread_path(t1.thread_id)
    p2 = threads.storage.thread_path(t2.thread_id)

    # In-place display-only edit (directory mtime unchanged) on healthy non-zero updated_at thread.
    raw1 = json.loads(p1.read_text(encoding="utf-8"))
    raw1["model_context_usage"] = {"current_tokens": 999}
    with p1.open("r+", encoding="utf-8") as handle:
        json.dump(raw1, handle)
        handle.truncate()

    raw2 = json.loads(p2.read_text(encoding="utf-8"))
    raw2["model_context_usage"] = {"current_tokens": 888}
    with p2.open("r+", encoding="utf-8") as handle:
        json.dump(raw2, handle)
        handle.truncate()

    with index._connection(read_only=True) as ro_conn:
        assert ro_conn is not None
        ready, changed = index._readonly_index_ready(ro_conn)
        assert ready is True
        assert changed == []

    # In-place sort-key edit must still be detected by _probe_identities_readonly.
    raw1["updated_at"] = float(raw1["updated_at"]) + 100.0
    with p1.open("r+", encoding="utf-8") as handle:
        json.dump(raw1, handle)
        handle.truncate()
    raw2["updated_at"] = float(raw2["updated_at"]) + 100.0
    with p2.open("r+", encoding="utf-8") as handle:
        json.dump(raw2, handle)
        handle.truncate()

    with index._connection(read_only=True) as ro_conn:
        assert ro_conn is not None
        ready, changed = index._readonly_index_ready(ro_conn)
        assert ready is False
        assert set(changed) == {p1.name, p2.name}

    # Corrupt edit must never be skipped.
    p1.write_text("{corrupt", encoding="utf-8")
    _, errors = threads.list_report(limit=10)
    assert any(err.get("thread_id") == t1.thread_id for err in errors)
