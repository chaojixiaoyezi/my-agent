"""同一用户的普通规划与展示：只使用新建的合成输入。"""
from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import ConversationStore, session_list_index
from agent_py_agent.agent.conversation import runtime as conversation_runtime
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_json, put_kept


def _write_sample(path, sequence):
    with kept_files.writable_process_scope():
        put_kept(path, {"sequence": sequence})


def test_kept_schedule_generation_reads_enabled_family_map_once(tmp_path):
    owner = tmp_path / "owners" / "local" / "alice"
    owner.mkdir(parents=True)
    directory = owner / "conversations" / "wake_queue" / "urgent"
    try:
        _write_sample(directory / "first.json", 1)
        with sqlite_wakeup(), patch.object(kept_files, "_probe_family_changes_map",
                                           wraps=kept_files._probe_family_changes_map) as reads:
            stamp = kept_files.probe_dir_generation(directory)
        assert stamp is not None and stamp[0] == 1
        assert reads.call_count == 1
    finally:
        kept_files.close_connections(owner, scope="user")


def test_kept_schedule_generation_sees_committed_change_next_wake(tmp_path):
    owner = tmp_path / "owners" / "local" / "alice"
    owner.mkdir(parents=True)
    directory = owner / "conversations" / "wake_queue" / "normal"
    try:
        _write_sample(directory / "first.json", 1)
        with sqlite_wakeup():
            before = kept_files.probe_dir_generation(directory)
        with ThreadPoolExecutor(max_workers=1) as writer:
            writer.submit(_write_sample, directory / "second.json", 2).result()
        with sqlite_wakeup():
            after = kept_files.probe_dir_generation(directory)
        assert before is not None and after is not None
        assert before[0] == after[0] == 1 and after[3] == before[3] + 1
    finally:
        kept_files.close_connections(owner, scope="user")


def _publish_task(root, title, now):
    tasks = ConversationStore(root).session_tasks
    task = tasks.create(SessionTaskDraft("sender", "reader", title), now=now)
    tasks._list_index().refresh_page(budget=RetentionScanBudget.default())
    return task.task_id


@pytest.mark.parametrize("runtime", [True, False], ids=["runtime", "legacy"])
def test_published_page_reads_header_once_in_existing_snapshot(tmp_path, monkeypatch, runtime):
    owner = tmp_path / "owners" / "local" / "alice" if runtime else tmp_path / "old-layout"
    owner.mkdir(parents=True)
    root = owner / "conversations"
    try:
        first = _publish_task(root, "first", 1.0)
        index = ConversationStore(root).session_tasks._list_index()
        original = session_list_index.readonly_sqlite_connection
        statements = []

        @contextmanager
        def observe(path, *, blocking, stable_wal_snapshot, deadline=None, require_private_directory=True):
            with original(path, blocking=blocking, stable_wal_snapshot=stable_wal_snapshot,
                          deadline=deadline, require_private_directory=require_private_directory) as conn:
                conn.set_trace_callback(statements.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        monkeypatch.setattr(session_list_index, "readonly_sqlite_connection", observe)
        with sqlite_wakeup():
            page = index.page(limit=1, filter_key="reader", projection_only=True)
        assert [row["task_id"] for row in page["items"]] == [first]
        relation = "conv_list_meta" if runtime else "meta"
        selects = [sql for sql in statements if f" FROM {relation} " in sql]
        assert len(selects) == 1, selects
    finally:
        if runtime:
            kept_files.close_connections(owner, scope="user")


@pytest.mark.parametrize("runtime", [True, False], ids=["runtime", "legacy"])
def test_published_page_sees_separate_writer_next_wake(tmp_path, runtime):
    owner = tmp_path / "owners" / "local" / "alice" if runtime else tmp_path / "old-layout"
    owner.mkdir(parents=True)
    root = owner / "conversations"
    try:
        first = _publish_task(root, "first", 1.0)
        index = ConversationStore(root).session_tasks._list_index()
        with sqlite_wakeup():
            before = index.page(limit=2, filter_key="reader", projection_only=True)
        with ThreadPoolExecutor(max_workers=1) as writer:
            second = writer.submit(_publish_task, root, "second", 2.0).result()
        with sqlite_wakeup():
            after = index.page(limit=2, filter_key="reader", projection_only=True)
        assert [row["task_id"] for row in before["items"]] == [first]
        assert [row["task_id"] for row in after["items"]] == [second, first]
        assert after["publication_position"] > before["publication_position"]
    finally:
        if runtime:
            kept_files.close_connections(owner, scope="user")


def _idle_progress(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create(owner_id="local/alice", title="ordinary")
    directory = store.storage.policies_dir
    directory.mkdir(parents=True, exist_ok=True)
    # 合成一处早已存在的空目录，不靠 sleep 把新目录等成可信的旧目录。
    os.utime(directory, (100, 100))
    scheduler = SimpleNamespace(store=store)
    with sqlite_wakeup():
        assert conversation_runtime._gateway_due_progress_page(
            scheduler, current=100.0, deadline=float("inf"),
        ) == []
    assert scheduler._gateway_progress_idle_state is not None
    return scheduler, thread.thread_id


def test_progress_sweep_reads_start_revision_once_and_checks_end(tmp_path):
    scheduler, thread_id = _idle_progress(tmp_path)
    scheduler.store.progress.create({"thread_id": thread_id, "now": 100.0, "interval_seconds": 60})
    with sqlite_wakeup(), patch.object(conversation_runtime, "planning_dir_revision",
                                       wraps=conversation_runtime.planning_dir_revision) as reads:
        due = conversation_runtime._gateway_due_progress_page(
            scheduler, current=101.0, deadline=float("inf"),
        )
    assert due == []
    assert reads.call_count == 2  # 普通写入使旧快照失效：读前一次，读后再取一次。


def test_progress_next_wake_observes_other_writers_new_due_policy(tmp_path):
    scheduler, thread_id = _idle_progress(tmp_path)
    with ThreadPoolExecutor(max_workers=1) as writer:
        policy = writer.submit(scheduler.store.progress.create, {
            "thread_id": thread_id, "now": 100.0, "interval_seconds": 5,
        }).result()
    with sqlite_wakeup():
        due = conversation_runtime._gateway_due_progress_page(
            scheduler, current=106.0, deadline=float("inf"),
        )
    assert [entry.policy_id for entry in due] == [policy.policy_id]


def _wake_probe(tmp_path):
    writer = RuntimeRepository(tmp_path / "runtime.db")
    reader = RuntimeRepository(writer.db_path, read_only=True, existing_only=True)
    scheduler = SimpleNamespace()
    agent = SimpleNamespace(subagents=SimpleNamespace(runtime_db=reader))
    return writer, scheduler, partial(
        conversation_runtime.BackgroundMainAgentScheduler._wake_queue_might_have_work, scheduler, agent,
    )


def test_due_runtime_wake_reads_in_memory_revision_once(tmp_path):
    writer, scheduler, check = _wake_probe(tmp_path)
    writer.upsert_wake(root_task_id="scheduled", next_due_at=20, kind="sleep")
    # 和既有稳定库夹具一样，只把合成文件时间设置为过去；不暂停测试等待时间阈值。
    for suffix in ("", "-wal", "-journal"):
        path = Path(f"{writer.db_path}{suffix}")
        if path.exists():
            os.utime(path, (100, 100))
    with sqlite_wakeup():
        assert not check(now=10)
    assert scheduler._runtime_wake_idle_state[2] == 20
    with sqlite_wakeup(), patch.object(conversation_runtime, "_runtime_wake_db_revision",
                                       wraps=conversation_runtime._runtime_wake_db_revision) as reads:
        assert check(now=20)
    assert reads.call_count == 1


def test_runtime_next_wake_observes_other_writers_due_entry(tmp_path):
    writer, _scheduler, check = _wake_probe(tmp_path)
    with sqlite_wakeup():
        assert not check(now=10)
    with ThreadPoolExecutor(max_workers=1) as other:
        other.submit(writer.upsert_wake, root_task_id="due", next_due_at=12, kind="sleep").result()
    with sqlite_wakeup():
        assert check(now=12)


def test_legacy_published_head_accepts_optional_position_not_yet_written(tmp_path):
    index = session_list_index.SessionListIndex(tmp_path / "tasks", kind="session_task", reader=lambda path: (kept_json(path), None))
    # 新建的旧格式展示索引：从未发表过变更位置，不写入假值。
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany("INSERT INTO meta VALUES (?, ?)", [
            ("page_epoch", "first"), ("generation", "3"), ("complete", "1"), ("directory", "ordinary"),
        ])
        assert index._published_head(conn, runtime=False) == ("first:3", 0, True, "ordinary")
