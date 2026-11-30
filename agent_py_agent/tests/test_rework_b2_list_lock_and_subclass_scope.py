"""Rework-R2 回归：Opus P1-1（track_task_change 写窗口串行化）、Astra F3/Opus P1-2（作用域内子类建表）与 Astra F4（无锁公开列表与纯展示更新跳过 SQLite 写锁）。"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import session_list_index as sli_mod
from agent_py_agent.agent.conversation.context_usage import save_context_usage_snapshot
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.conversation.session_task_pending_index import SessionTaskPendingIndex
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft, SessionTaskUpdate
from agent_py_agent.agent.conversation.thread_read_index import ThreadReadIndex
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope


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
