"""Rework-R2 回归：Opus P1-1（track_task_change 写窗口串行化）、Astra F3/Opus P1-2（作用域内子类建表）与 Astra F4（无锁公开列表与纯展示更新跳过 SQLite 写锁）。"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import ConversationStore, store_threads
from agent_py_agent.agent.conversation import session_list_index as sli_mod
from agent_py_agent.agent.conversation.context_usage import save_context_usage_snapshot
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.conversation.session_task_pending_index import SessionTaskPendingIndex
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft, SessionTaskUpdate
from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget


def _json_reader(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return {}, {"code": "READ_ERROR", "detail": str(exc)}


def _usage_payload(tokens: int) -> dict[str, object]:
    return {
        "schema": "model_visible_context_usage.v1",
        "estimated": True,
        "context_window_tokens": 128_000,
        "compact_trigger_tokens": 115_200,
        "current_tokens": tokens,
        "prompt_tokens": 10_000,
        "messages_tokens": max(0, tokens - 10_000),
        "runtime_guidance_tokens": 0,
        "tool_schema_tokens": 0,
        "protocol": "native",
    }


def _seed_tasks(root: Path, count: int) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        payload = {
            "task_id": f"t{idx:04d}",
            "target_thread_id": "th-main",
            "created_at": float(idx + 1),
            "metadata": {"result_artifacts": [{"artifact_id": f"art-{idx:04d}"}]},
        }
        (root / f"t{idx:04d}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_reader_overlapping_track_window_does_not_restart_pass(tmp_path: Path) -> None:
    root = tmp_path / "session_tasks"
    _seed_tasks(root, 400)
    index = SessionListIndex(root, kind="session_task", reader=_json_reader)
    for _ in range(30):
        if index.page(limit=10)["coverage"] == "complete":
            break
    else:
        pytest.fail("initial backfill did not complete")

    epoch, head, _ = index.task_change_page("", 0, limit=10)
    with closing(sqlite3.connect(index.path.as_uri() + "?mode=ro", uri=True)) as ro:
        gen_before = ro.execute("SELECT value FROM meta WHERE key='generation'").fetchone()[0]

    target = root / "t0007.json"
    reader_results: dict[str, object] = {}

    def concurrent_reader() -> None:
        reader_results["page"] = index.page(limit=10)["coverage"]
        reader_results["tcp"] = index.task_change_page(epoch, head, limit=10)

    with index.track_task_change(target):
        tmp = root / ".tmp-t0007"
        tmp.write_text(
            json.dumps({"task_id": "t0007", "target_thread_id": "th-main", "created_at": 999.0}),
            encoding="utf-8",
        )
        os.replace(tmp, target)
        reader = threading.Thread(target=concurrent_reader)
        reader.start()
        time.sleep(0.25)
        # Writable fallback must wait on locked_json_path while track_task_change holds the lock.
        reader_finished_early = not reader.is_alive()

    reader.join(timeout=10.0)
    assert not reader.is_alive()
    assert reader_finished_early is False
    assert reader_results["page"] == "complete"
    tcp_epoch, tcp_head, tcp_rows = reader_results["tcp"]
    assert tcp_epoch == epoch
    assert tcp_head >= head
    assert any(row[1] == "t0007.json" for row in tcp_rows)

    with closing(sqlite3.connect(index.path.as_uri() + "?mode=ro", uri=True)) as ro:
        gen_after = ro.execute("SELECT value FROM meta WHERE key='generation'").fetchone()[0]
        complete_after = ro.execute("SELECT value FROM meta WHERE key='complete'").fetchone()[0]
    assert gen_after == gen_before
    assert complete_after == "1"
    assert index.page(limit=10)["coverage"] == "complete"


def test_steady_state_reads_still_lock_free_with_tracked_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "session_tasks"
    _seed_tasks(root, 12)
    index = SessionListIndex(root, kind="session_task", reader=_json_reader)
    assert index.page(limit=10)["coverage"] == "complete"
    assert index.artifact_tasks("art-0001")["coverage"] == "complete"
    epoch, head, _ = index.task_change_page("", 0, limit=10)

    lock_calls: list[Path] = []
    real_lock = sli_mod.locked_json_path

    @contextmanager
    def spy_lock(path, *args, **kwargs):
        lock_calls.append(Path(path))
        with real_lock(path, *args, **kwargs) as handle:
            yield handle

    monkeypatch.setattr(sli_mod, "locked_json_path", spy_lock)
    assert index.page(limit=5, filter_key="th-main")["coverage"] == "complete"
    assert index.first_pages(["th-main"], limit=5)["th-main"]["coverage"] == "complete"
    assert index.task_change_page(epoch, head, limit=5)[0] == epoch
    assert index.artifact_tasks("art-0001")["coverage"] == "complete"
    assert lock_calls == []


def test_pending_index_publish_inside_owned_scope_fresh_and_legacy_v1_db(tmp_path: Path) -> None:
    fresh_root = tmp_path / "fresh_tasks"
    fresh_root.mkdir()
    fresh_task = fresh_root / "t1.json"
    fresh_task.write_text(
        json.dumps({"task_id": "t1", "status": "done", "created_at": 1.0,
                    "metadata": {"task_learning_enqueue": {"status": "pending"}}}),
        encoding="utf-8",
    )
    pending = SessionTaskPendingIndex(fresh_root, reader=_json_reader)
    with sqlite_connection_scope(True):
        pending.publish(fresh_task)
    page = pending.page(limit=10)
    assert [item["task_id"] for item in page["items"]] == ["t1"]
    with closing(sqlite3.connect(pending.path)) as conn:
        assert conn.execute("SELECT path FROM task_references").fetchall() == [("t1.json",)]
        assert conn.execute("SELECT value FROM meta WHERE key='references_schema'").fetchone()[0] == "2"

    # Legacy v1 DB created by base SessionListIndex at exact same path.
    legacy_root = tmp_path / "legacy_tasks"
    legacy_root.mkdir()
    legacy_task = legacy_root / "t2.json"
    legacy_task.write_text(
        json.dumps({"task_id": "t2", "status": "done", "created_at": 2.0,
                    "metadata": {"task_learning_enqueue": {"status": "pending"}}}),
        encoding="utf-8",
    )
    pending_legacy = SessionTaskPendingIndex(legacy_root, reader=_json_reader)
    base = SessionListIndex(legacy_root, kind="session_task", reader=_json_reader)
    base.path = pending_legacy.path
    with base._connection() as conn:
        base._put_meta(conn, "complete", 1)
    with sqlite_connection_scope(True):
        pending_legacy.publish(legacy_task)
    with closing(sqlite3.connect(pending_legacy.path)) as conn:
        assert conn.execute("SELECT path FROM task_references").fetchall() == [("t2.json",)]
        assert conn.execute("SELECT value FROM meta WHERE key='references_schema'").fetchone()[0] == "2"


def test_thread_list_report_and_display_saves_unblocked_under_writer_lock(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = ConversationStore(tmp_path / "conversations")
    ws_dir = tmp_path / "ws_one"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ws_one = str(ws_dir.resolve())
    t_old = store.threads.create(canonical_user_id="u1", title="old", workspace_root=ws_one)
    t_new = store.threads.create(canonical_user_id="u1", title="new", workspace_root=ws_one)
    t_new = store.threads.update_atomic(t_new.thread_id, lambda row: replace(row, updated_at=row.updated_at + 10.0))
    index = ThreadReadIndex(store.threads)
    assert index.page(limit=10)["coverage"] == "complete"
    path_new = store.storage.thread_path(t_new.thread_id)

    stmts: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        if index.path.name in str(args[0]):
            conn.set_trace_callback(stmts.append)
        return conn

    caplog.set_level(logging.WARNING)
    with patch.object(sqlite3, "connect", tracing_connect):
        with closing(real_connect(index.path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                # 1) Public list_report succeeds without waiting for writer and preserves order/cloning.
                listed, errors = store.threads.list_report(limit=10, workspace_dir=ws_one)
                assert not errors
                assert [row.thread_id for row in listed] == [t_old.thread_id, t_new.thread_id]
                listed[0].metadata["tampered"] = True
                assert "tampered" not in store.threads.require(t_old.thread_id).metadata

                # 2) Out-of-scope identical publish skips write lock completely.
                index.publish(path_new)

                # 3) Display-only saves succeed under contention with 0 SQLite writes & 0 publish warnings.
                stmts.clear()
                with sqlite_connection_scope(True):
                    assert save_context_usage_snapshot(store, t_new, _usage_payload(15_000)) is True
                    updated_metrics = store.model_usage.update_metrics(
                        t_new.thread_id,
                        {"schema": "model_runtime_metrics.v1", "sampled_at_ns": 100},
                    )
                    assert updated_metrics.model_metrics["sampled_at_ns"] == 100
                    # Re-publishing the thread path for display-only stamp change also avoids write lock.
                    index.publish(path_new)
                assert not any(
                    sql.strip().upper().startswith(("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE"))
                    for sql in stmts
                )
            finally:
                writer.rollback()

    assert not any("THREAD_INDEX_PUBLISH_FAILED" in rec.message for rec in caplog.records)
    reloaded = store.threads.require(t_new.thread_id)
    assert reloaded.model_context_usage["current_tokens"] == 15_000
    assert reloaded.model_metrics["sampled_at_ns"] == 100

    # Real sort/workspace updates still publish and expire old cursors.
    first_page = index.page(limit=1)
    assert first_page["next_cursor"] is not None
    store.threads.update_atomic(t_old.thread_id, lambda row: replace(row, updated_at=t_new.updated_at + 100.0))
    assert index.page(limit=1, cursor=first_page["next_cursor"])["coverage"] == "expired"
    final_rows, final_errors = store.threads.list_report(limit=10)
    assert not final_errors
    assert [row.thread_id for row in final_rows] == [t_new.thread_id, t_old.thread_id]


def test_session_task_advance_create_accepted_done_inside_scope(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "conversations")
    tasks = store.session_tasks
    t1 = store.threads.create().thread_id
    t2 = store.threads.create().thread_id
    with sqlite_connection_scope(True):
        task = tasks.create(SessionTaskDraft(t1, t2, "scoped lifecycle"))
        for state in ("accepted", "done"):
            res = tasks.advance(task.task_id, SessionTaskUpdate(state))
            assert res.status == state
            assert tasks.load(task.task_id).status == state
    with closing(sqlite3.connect(tasks._learning_index().path)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "task_references" in tables
        assert conn.execute("SELECT value FROM meta WHERE key='references_schema'").fetchone()[0] == "2"
    assert tasks.pending_learning_page()["coverage"] == "complete"


def _seed_80_threads_and_converge(store: ConversationStore):
    threads = [store.threads.create(canonical_user_id="u1", title=f"t-{i}") for i in range(80)]
    index = ThreadReadIndex(store.threads)
    for _ in range(5):
        if index.page(limit=50)["coverage"] == "complete":
            break
    else:
        pytest.fail("80-thread index did not converge")
    rows, err = store.threads.list_report(limit=50)
    assert len(rows) == 50 and not err
    return threads, index


def test_80_threads_display_save_then_list_report_unblocked_under_writer_lock(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "conversations")
    threads, index = _seed_80_threads_and_converge(store)
    target = threads[0]
    path = store.storage.thread_path(target.thread_id)
    stmts: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        if index.path.name in str(args[0]):
            conn.set_trace_callback(stmts.append)
        return conn

    with patch.object(sqlite3, "connect", tracing_connect):
        with closing(real_connect(index.path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                dir_before = store.storage.threads_dir.stat().st_mtime_ns
                t0 = time.monotonic()
                assert save_context_usage_snapshot(store, target, _usage_payload(12_000)) is True
                t_disp = time.monotonic() - t0
                assert store.storage.threads_dir.stat().st_mtime_ns != dir_before

                t1 = time.monotonic()
                listed, err = store.threads.list_report(limit=50)
                t_list = time.monotonic() - t1

                assert len(listed) == 50 and not err
                assert t_disp < 1.0 and t_list < 1.0
                # Exact no-op publish also remains non-blocking.
                index.publish(path)
                assert not any(
                    sql.strip().upper().startswith(("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE"))
                    for sql in stmts
                )
            finally:
                writer.rollback()


def test_three_consecutive_display_updates_then_list_zero_dml(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "conversations")
    threads, index = _seed_80_threads_and_converge(store)
    counts: Counter[str] = Counter()
    real_connect = sqlite3.connect

    def trace(statement: str) -> None:
        parts = statement.upper().split()
        if parts and parts[0] in {"INSERT", "DELETE", "UPDATE", "REPLACE", "COMMIT", "BEGIN"}:
            key = " ".join(parts[:2]) if parts[0] == "BEGIN" and len(parts) > 1 else parts[0]
            counts[key] += 1

    def record_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if index.path.name in str(database):
            conn.set_trace_callback(trace)
        return conn

    with patch.object(sqlite3, "connect", record_connect):
        for thread, tokens in zip(threads[-3:], (13_000, 14_000, 15_000), strict=True):
            counts.clear()
            assert save_context_usage_snapshot(store, thread, _usage_payload(tokens)) is True
            assert counts == {}
            counts.clear()
            rows, err = store.threads.list_report(limit=50)
            assert len(rows) == 50
            assert err == []
            assert not any(k in counts for k in ("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE", "REPLACE"))


def test_unclassified_mutations_detected_never_falsely_complete_and_converge(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "conversations")
    threads, index = _seed_80_threads_and_converge(store)
    real_connect = sqlite3.connect

    # 1) Display-only change first, then external create under writer lock -> PARTIAL (never blocks 5s, never falsely complete).
    assert save_context_usage_snapshot(store, threads[0], _usage_payload(11_000)) is True
    ext_new = store.threads.storage.thread_path("thread-ext-new")
    ext_new_payload = store.threads.require(threads[0].thread_id).to_dict()
    ext_new_payload["thread_id"] = "thread-ext-new"
    ext_new_payload["updated_at"] = threads[-1].updated_at + 500.0
    ext_new.write_text(json.dumps(ext_new_payload), encoding="utf-8")

    with closing(real_connect(index.path, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            t0 = time.monotonic()
            rows, errs = store.threads.list_report(limit=50)
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0
            assert len(rows) == 50
            assert any(e.get("error_code") == "THREAD_INDEX_PARTIAL" for e in errs)
        finally:
            writer.rollback()

    for _ in range(5):
        if index.maintain()["coverage"] == "complete":
            break
    rows, errs = store.threads.list_report(limit=50)
    assert not errs and rows[-1].thread_id == "thread-ext-new"

    # 2) External delete -> detected, never falsely complete, converges after maintain.
    cursor_before = index.page(limit=1)["next_cursor"]
    assert cursor_before is not None
    ext_new.unlink()
    rows, errs = store.threads.list_report(limit=50)
    assert all(r.thread_id != "thread-ext-new" for r in rows)
    for _ in range(5):
        if index.maintain()["coverage"] == "complete":
            break
    assert index.page(limit=1, cursor=cursor_before)["coverage"] == "expired"
    rows, errs = store.threads.list_report(limit=50)
    assert not errs and rows[-1].thread_id == threads[-1].thread_id

    # 3) External atomic same-name replace promoting threads[1] to newest -> detected and reordered.
    p1 = store.storage.thread_path(threads[1].thread_id)
    raw1 = json.loads(p1.read_text(encoding="utf-8"))
    raw1["updated_at"] = threads[-1].updated_at + 600.0
    tmp_replace = store.storage.threads_dir / ".tmp-replace"
    tmp_replace.write_text(json.dumps(raw1), encoding="utf-8")
    os.replace(tmp_replace, p1)
    for _ in range(5):
        if index.maintain()["coverage"] == "complete":
            break
    rows, errs = store.threads.list_report(limit=50)
    assert not errs and rows[-1].thread_id == threads[1].thread_id

    # 4) In-place sort change on top candidate without dir mtime change -> detected, and under busy writer still returns PARTIAL quickly.
    p_top = store.storage.thread_path(threads[-1].thread_id)
    raw_top = json.loads(p_top.read_text(encoding="utf-8"))
    raw_top["updated_at"] = threads[-1].updated_at + 700.0
    with p_top.open("r+", encoding="utf-8") as fh:
        json.dump(raw_top, fh)
        fh.truncate()
    with closing(real_connect(index.path, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            t0 = time.monotonic()
            rows, errs = store.threads.list_report(limit=50)
            assert time.monotonic() - t0 < 1.0
            assert any(e.get("error_code") == "THREAD_INDEX_PARTIAL" for e in errs)
            assert rows[-1].thread_id == threads[-1].thread_id
        finally:
            writer.rollback()
    # Initialized list_report stays 100% read-only (0 DML) and returns PARTIAL; index.maintain() converges,
    # and the subsequent list_report is clean and complete.
    dml_stmts: list[str] = []

    def tracing_ro_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        if index.path.name in str(args[0]):
            conn.set_trace_callback(dml_stmts.append)
        return conn

    with patch.object(sqlite3, "connect", tracing_ro_connect):
        rows, errs = store.threads.list_report(limit=50)
    assert any(e.get("error_code") == "THREAD_INDEX_PARTIAL" for e in errs)
    assert rows[-1].thread_id == threads[-1].thread_id
    assert not any(
        s.strip().upper().startswith(("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE", "REPLACE"))
        for s in dml_stmts
    )
    for _ in range(5):
        if index.maintain()["coverage"] == "complete":
            break
    else:
        pytest.fail("in-place sort edit did not converge after index.maintain()")
    rows, errs = store.threads.list_report(limit=50)
    assert not errs and rows[-1].thread_id == threads[-1].thread_id

    # 5) Corrupt file -> error reported and never silently dropped or falsely clean.
    p_corrupt = store.storage.thread_path(threads[-2].thread_id)
    p_corrupt.write_text("{corrupt", encoding="utf-8")
    _, errs = store.threads.list_report(limit=50)
    assert any(e.get("thread_id") == threads[-2].thread_id for e in errs)


def test_concurrent_display_creates_and_list_reports_thread_safe(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "conversations")
    threads, index = _seed_80_threads_and_converge(store)
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def display_worker(tid: str) -> None:
        try:
            barrier.wait(timeout=10.0)
            for step in range(10):
                t = store.threads.require(tid)
                save_context_usage_snapshot(store, t, _usage_payload(1000 + step))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def create_worker() -> None:
        try:
            barrier.wait(timeout=10.0)
            for i in range(4):
                store.threads.create(canonical_user_id="u1", title=f"conc-{i}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader_worker() -> None:
        try:
            barrier.wait(timeout=10.0)
            for _ in range(15):
                rows, _ = store.threads.list_report(limit=50)
                assert len(rows) == 50
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    workers = [
        threading.Thread(target=display_worker, args=(threads[0].thread_id,)),
        threading.Thread(target=display_worker, args=(threads[1].thread_id,)),
        threading.Thread(target=create_worker),
        threading.Thread(target=reader_worker),
        threading.Thread(target=reader_worker),
        threading.Thread(target=reader_worker),
    ]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=30.0)
        assert not w.is_alive()
    assert errors == []
    for _ in range(5):
        if index.maintain()["coverage"] == "complete":
            break
    final_rows, final_errs = store.threads.list_report(limit=100)
    assert not final_errs and len(final_rows) == 84


def _child_python_cmd() -> list[str]:
    return [sys.executable, *([] if getattr(sys, "_is_gil_enabled", lambda: True)() else ["-X", "gil=0"]), "-B"]


def _trace_write_sql(db_name: str):
    real_connect = sqlite3.connect
    stmts: list[str] = []
    enabled = {"on": False}

    def tracing_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if db_name in str(database):
            def _record(sql: str) -> None:
                if enabled["on"]:
                    stmts.append(sql)

            conn.set_trace_callback(_record)
        return conn

    def write_ops() -> list[str]:
        out: list[str] = []
        for sql in stmts:
            parts = sql.lstrip().upper().split()
            if not parts:
                continue
            if parts[0] in {"INSERT", "UPDATE", "DELETE", "REPLACE"} or parts[:2] == ["BEGIN", "IMMEDIATE"]:
                out.append(" ".join(parts[:2]) if parts[0] == "BEGIN" else parts[0])
        return out

    return real_connect, tracing_connect, stmts, enabled, write_ops


@pytest.mark.parametrize("out_of_order", [False, True])
def test_warmed_scope_display_transitions_order_independent_under_writer_lock(
    tmp_path: Path, out_of_order: bool
) -> None:
    store = ConversationStore(tmp_path / "conversations")
    threads, index = _seed_80_threads_and_converge(store)
    real_connect, tracing_connect, stmts, enabled, write_ops = _trace_write_sql(index.path.name)

    with patch.object(sqlite3, "connect", tracing_connect), sqlite_connection_scope(True):
        # Warm writable connection inside this request scope, then converge again.
        store.threads.create(canonical_user_id="u1", title="warm-seed")
        for _ in range(6):
            if index.maintain()["coverage"] == "complete":
                break
        else:
            pytest.fail("warmed scope did not converge")

        with closing(real_connect(index.path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                first_entered = threading.Event()
                allow_first_record = threading.Event()
                real_record = store_threads.record_display_dir_transition
                results: dict[str, object] = {}
                edges: dict[str, tuple[str, str]] = {}

                def controlled_record(root, before, after):
                    who = "A" if threading.current_thread().name == "disp-A" else "B"
                    edges[who] = (before, after)
                    if who == "A" and out_of_order:
                        first_entered.set()
                        assert allow_first_record.wait(10.0)
                    elif who == "A":
                        first_entered.set()
                    real_record(root, before, after)

                def run_a() -> None:
                    results["a"] = save_context_usage_snapshot(store, threads[0], _usage_payload(19001))

                with patch.object(store_threads, "record_display_dir_transition", controlled_record):
                    worker = threading.Thread(target=run_a, name="disp-A")
                    worker.start()
                    try:
                        assert first_entered.wait(10.0)
                        if not out_of_order:
                            allow_first_record.set()
                            worker.join(10.0)
                            assert not worker.is_alive()
                        results["b"] = save_context_usage_snapshot(store, threads[-1], _usage_payload(19002))
                    finally:
                        allow_first_record.set()
                        worker.join(10.0)
                    assert not worker.is_alive()
                    assert results == {"a": True, "b": True}

                with closing(real_connect(index.path)) as ro:
                    meta_dir = ro.execute("SELECT value FROM meta WHERE key='directory'").fetchone()[0]
                cur_dir = sli_mod._stamp(store.storage.threads_dir)
                root_key = str(index._resolved_root)
                assert sli_mod._is_verified_display_dir_transition(root_key, meta_dir, cur_dir) is True
                # Reverse direction must never be treated as verified.
                assert sli_mod._is_verified_display_dir_transition(root_key, cur_dir, meta_dir) is False

                stmts.clear()
                enabled["on"] = True
                try:
                    t0 = time.monotonic()
                    rows, errs = store.threads.list_report(limit=50)
                    elapsed = time.monotonic() - t0
                finally:
                    enabled["on"] = False
                assert len(rows) == 50
                assert errs == []
                assert elapsed < 1.0
                assert write_ops() == []
            finally:
                writer.rollback()

        # Structural mutation clears stale cached display edges for this root.
        store.threads.create(canonical_user_id="u1", title="clear-edges")
        assert sli_mod._is_verified_display_dir_transition(root_key, meta_dir, cur_dir) is False


@pytest.mark.parametrize("warm_scope", [True, False])
def test_cross_process_display_updates_readonly_under_lock_and_uncontested(
    tmp_path: Path, warm_scope: bool
) -> None:
    store = ConversationStore(tmp_path / "conversations")
    threads, index = _seed_80_threads_and_converge(store)
    real_connect, tracing_connect, stmts, enabled, write_ops = _trace_write_sql(index.path.name)

    def run_child_display(thread_id: str, tokens: int) -> None:
        script = (
            "from pathlib import Path; import sys; "
            "from agent_py_agent.agent.conversation import ConversationStore; "
            "from agent_py_agent.agent.conversation.context_usage import save_context_usage_snapshot; "
            "from agent_py_agent.tests.test_rework_b2_list_lock_and_subclass_scope import _usage_payload; "
            "st = ConversationStore(Path(sys.argv[1])); "
            "t = st.threads.require(sys.argv[2]); "
            "assert save_context_usage_snapshot(st, t, _usage_payload(int(sys.argv[3])))"
        )
        subprocess.run(
            [*_child_python_cmd(), "-c", script, str(store.storage.root), thread_id, str(tokens)],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )

    with patch.object(sqlite3, "connect", tracing_connect), (
        sqlite_connection_scope(True) if warm_scope else nullcontext()
    ):
        if warm_scope:
            store.threads.create(canonical_user_id="u1", title="warm-child-test")
            for _ in range(6):
                if index.maintain()["coverage"] == "complete":
                    break
            else:
                pytest.fail("warmed scope did not converge")

        with closing(real_connect(index.path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                run_child_display(threads[-1].thread_id, 14201)
                stmts.clear()
                enabled["on"] = True
                try:
                    t0 = time.monotonic()
                    rows, errs = store.threads.list_report(limit=50)
                    elapsed = time.monotonic() - t0
                finally:
                    enabled["on"] = False
                assert len(rows) == 50
                assert any(e.get("error_code") == "THREAD_INDEX_PARTIAL" for e in errs)
                assert elapsed < 1.0
                assert write_ops() == []
            finally:
                writer.rollback()

        for _ in range(6):
            if index.maintain()["coverage"] == "complete":
                break
        else:
            pytest.fail("index did not converge after cross-process display update")

        # 3 consecutive uncontested cross-process display updates + list_report(50): 0 write txns, 0 DML.
        for idx_step, t in enumerate(threads[-3:]):
            run_child_display(t.thread_id, 14300 + idx_step)
            stmts.clear()
            enabled["on"] = True
            try:
                rows, errs = store.threads.list_report(limit=50)
            finally:
                enabled["on"] = False
            assert len(rows) == 50
            assert any(e.get("error_code") == "THREAD_INDEX_PARTIAL" for e in errs)
            assert write_ops() == []

        for _ in range(6):
            if index.maintain()["coverage"] == "complete":
                break
        else:
            pytest.fail("index did not converge after 3 cross-process display updates")
        rows, errs = store.threads.list_report(limit=50)
        assert len(rows) == 50 and errs == []


def test_cross_process_create_during_display_and_same_size_dirty_marker(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "conversations")
    threads, index = _seed_80_threads_and_converge(store)
    assert not index._publish_dirty_path.exists()

    target_file = store.storage.thread_path(threads[0].thread_id)
    orig_update = store_threads.update_json_file_atomic
    created_info: dict[str, object] = {}

    def sync_point(path, mutator, *args, **kwargs):
        def wrapped(payload):
            result = mutator(payload)
            if Path(path) == target_file:
                child_code = (
                    "import json, sys; from pathlib import Path; "
                    "from agent_py_agent.agent.conversation import ConversationStore; "
                    "t = ConversationStore(Path(sys.argv[1])).threads.create(canonical_user_id='u1', title='ext-new'); "
                    "print(json.dumps({'id': t.thread_id}))"
                )
                proc = subprocess.run(
                    [*_child_python_cmd(), "-c", child_code, str(store.storage.root)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=True,
                )
                created_info.update(json.loads(proc.stdout))
                created_info["publish_failed_logged"] = (
                    "THREAD_INDEX_PUBLISH_FAILED" in proc.stderr and "locked" in proc.stderr
                )
            return result

        return orig_update(path, wrapped, *args, **kwargs)

    with closing(sqlite3.connect(index.path, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            with patch.object(store_threads, "update_json_file_atomic", sync_point):
                assert save_context_usage_snapshot(store, threads[0], _usage_payload(17_000)) is True
        finally:
            writer.rollback()

    assert created_info.get("publish_failed_logged") is True
    assert index._publish_dirty_path.exists()
    new_tid = str(created_info["id"])

    # After unlock, repeated list_report calls must stay PARTIAL (never falsely empty errors while missing new_tid).
    for _ in range(3):
        rows, errs = store.threads.list_report(limit=50)
        assert len(rows) == 50
        assert any(e.get("error_code") == "THREAD_INDEX_PARTIAL" for e in errs)

    for _ in range(6):
        if index.maintain()["coverage"] == "complete":
            break
    else:
        pytest.fail("index did not converge after cross-process publish failure")

    rows, errs = store.threads.list_report(limit=50)
    assert errs == []
    assert rows[-1].thread_id == new_tid

    # Simulated same-st_size cross-process publish failure (e.g. ext4 fixed-size dir or swap) caught via .dirty:
    # Even if a same-process display transition matches dir_stamp_before -> dir_stamp_after with identical st_size,
    # unacknowledged .dirty must force THREAD_INDEX_PARTIAL until maintain() converges and acks .dirty.
    s_before = sli_mod._stamp(store.storage.threads_dir)
    parts = s_before.split(":")
    s_same_size = f"{parts[0]}:{parts[1]}:{parts[2]}:{int(parts[3]) + 10}:{int(parts[4]) + 10}"
    sli_mod.record_display_dir_transition(store.storage.threads_dir, s_before, s_same_size)
    assert sli_mod._is_verified_display_dir_transition(str(index._resolved_root), s_before, s_same_size) is True

    child_dirty = (
        "import sys; from pathlib import Path; "
        "from agent_py_agent.agent.conversation import ConversationStore; "
        "from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex; "
        "ThreadReadIndex(ConversationStore(Path(sys.argv[1])).threads).mark_publish_dirty()"
    )
    subprocess.run([*_child_python_cmd(), "-c", child_dirty, str(store.storage.root)], check=True, timeout=30)
    real_stamp = sli_mod._stamp

    def same_size_stamp(p: Path) -> str:
        if Path(p) == store.storage.threads_dir:
            return s_same_size
        return real_stamp(p)

    with patch.object(sli_mod, "_stamp", same_size_stamp):
        rows, errs = store.threads.list_report(limit=50)
    assert any(e.get("error_code") == "THREAD_INDEX_PARTIAL" for e in errs)
    for _ in range(6):
        if index.maintain()["coverage"] == "complete":
            break
    else:
        pytest.fail("index did not converge after same-size .dirty")
    rows, errs = store.threads.list_report(limit=50)
    assert errs == [] and rows[-1].thread_id == new_tid


def test_warmed_scope_nonblocking_borrow_fails_fast_and_restores_busy_timeout(tmp_path: Path) -> None:
    store = ConversationStore(tmp_path / "conversations")
    threads, index = _seed_80_threads_and_converge(store)

    with sqlite_connection_scope(True):
        # Warm both writable and read-only scoped connections with normal 5000ms busy_timeout.
        t_warm = store.threads.create(canonical_user_id="u1", title="warm-timeout-test")
        for _ in range(6):
            if index.maintain()["coverage"] == "complete":
                break
        rows, errs = store.threads.list_report(limit=50)
        assert len(rows) == 50 and errs == []

        # Create an unpublished thread on disk so index.maintain(budget=...) must enter BEGIN IMMEDIATE.
        ext_path = store.storage.thread_path("thread-ext-timeout")
        ext_payload = t_warm.to_dict()
        ext_payload["thread_id"] = "thread-ext-timeout"
        ext_payload["updated_at"] = t_warm.updated_at + 10.0
        ext_path.write_text(json.dumps(ext_payload), encoding="utf-8")

        with closing(sqlite3.connect(index.path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                budget = RetentionScanBudget(128, 1024 * 1024, time.monotonic() + 5.0)
                t0 = time.monotonic()
                with pytest.raises(sqlite3.OperationalError):
                    index.maintain(budget=budget)
                assert time.monotonic() - t0 < 1.0

                # Non-blocking read borrow on reused RO connection also restores 5000ms on exit.
                with index._connection(read_only=True, blocking=False) as ro_conn:
                    assert ro_conn is not None
                    assert ro_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 0
                with index._connection(read_only=True, blocking=True) as ro_conn:
                    assert ro_conn is not None
                    assert ro_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000

                # Non-blocking write borrow directly on reused writable connection must fail fast and restore 5000ms.
                t1 = time.monotonic()
                with pytest.raises(sqlite3.OperationalError):
                    with index._connection(blocking=False) as rw_conn:
                        assert rw_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 0
                        rw_conn.execute("BEGIN IMMEDIATE")
                assert time.monotonic() - t1 < 1.0
            finally:
                writer.rollback()

        # Subsequent normal blocking write/publish inside the same warmed scope must still observe busy_timeout=5000
        # and wait through brief contention rather than failing immediately with timeout=0.
        with index._scoped_write_connection() as scoped_conn:
            assert scoped_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000

        holder_ready = threading.Event()
        holder_done = threading.Event()

        def brief_holder() -> None:
            with closing(sqlite3.connect(index.path, timeout=0)) as lock:
                lock.execute("BEGIN IMMEDIATE")
                holder_ready.set()
                time.sleep(0.15)
                lock.rollback()
            holder_done.set()

        t_hold = threading.Thread(target=brief_holder)
        t_hold.start()
        try:
            assert holder_ready.wait(5.0)
            updated = store.threads.update_atomic(
                t_warm.thread_id, lambda row: replace(row, updated_at=row.updated_at + 50.0)
            )
        finally:
            t_hold.join(5.0)
        assert not t_hold.is_alive() and holder_done.is_set()

        for _ in range(6):
            if index.maintain()["coverage"] == "complete":
                break
        else:
            pytest.fail("index did not converge after non-blocking borrow test")
        rows, errs = store.threads.list_report(limit=50)
        assert not errs and rows[-1].thread_id == updated.thread_id


def test_verified_display_dir_transition_allows_ext4_st_size_growth_only(tmp_path: Path) -> None:
    root = tmp_path / "threads"
    root.mkdir(parents=True, exist_ok=True)
    root_key = sli_mod._resolved_display_root_key(root)
    sli_mod.clear_display_dir_transitions(root)
    try:
        before = "100:200:4096:1000:1000"
        after_grown = "100:200:8192:2000:2000"
        after_new_inode = "100:201:8192:2000:2000"
        sli_mod.record_display_dir_transition(root, before, after_grown)
        assert sli_mod._is_verified_display_dir_transition(root_key, before, after_grown) is True
        sli_mod.record_display_dir_transition(root, before, after_new_inode)
        assert sli_mod._is_verified_display_dir_transition(root_key, before, after_new_inode) is False
    finally:
        sli_mod.clear_display_dir_transitions(root)
