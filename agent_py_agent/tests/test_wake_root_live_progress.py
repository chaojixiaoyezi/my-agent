from __future__ import annotations

import errno
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.scheduler.watchdog import EVIDENCE_LIMIT_COUNT


def _new_store(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "wake-live-local", "now": 10.0})
    return store, thread.thread_id


def _publish(store, thread, task, *, urgent=False, ordinary_root=False):
    request = {
        "thread_id": thread,
        "urgency": "urgent" if urgent else "normal",
        "reason": "agent_event" if ordinary_root else "session_task",
        "dedupe_key": f"session_task:{task}:dispatch",
        "retain_handled": True,
    }
    if ordinary_root:
        # 合法旧普通事件的根不一定出现在 v1 会话任务表里。
        request["root_task_id"] = task
    else:
        store.tasks.bind({"thread_id": thread, "task_id": task, "now": 20.0})
        request["metadata"] = {"session_task_id": task}
    return store.wakes.raise_signal(request)


def _root_rows(store, thread):
    uri = store.storage.wake_task_index_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return Counter(conn.execute("SELECT wake_id FROM root_locators WHERE thread_id=?", (thread,)))


def test_live_publication_does_not_restart_historical_root_pages(tmp_path):
    store, thread = _new_store(tmp_path)
    old = {
        task_id: _publish(store, thread, task_id, ordinary_root=(i == 95)).wake_signal_id
        for i in range(96)
        for task_id in (f"old-{i:03d}",)
    }
    assert publication.advance_root_wake_index(store.storage, EVIDENCE_LIMIT_COUNT, rebuild=True) is False
    old_ids = set(old.values())
    new_ids = set()
    trace = []
    ready = False
    for tick in range(12):
        if tick == 3:
            store = ConversationStore(store.storage.root, initialize=False)
        signal = _publish(store, thread, f"new-{tick:03d}")
        new_ids.add(signal.wake_signal_id)
        ready = publication.advance_root_wake_index(store.storage, EVIDENCE_LIMIT_COUNT)
        rows = _root_rows(store, thread)
        done = len({row[0] for row in rows} & old_ids)
        trace.append((done, len(old_ids) - done, rows[(signal.wake_signal_id,)]))
        assert len({row[0] for row in rows} & new_ids) == len(new_ids)
        if ready:
            break
    assert ready, f"old registered / old pending / latest new registered: {trace}"
    assert all(first[0] <= second[0] for first, second in zip(trace, trace[1:]))
    assert _root_rows(store, thread) == Counter((wake_id,) for wake_id in old_ids | new_ids), trace
    for task_id in old:
        assert publication.root_wake_pending(store.storage, (task_id,), "", EVIDENCE_LIMIT_COUNT)


def _partial_index(tmp_path, monkeypatch):
    store, thread = _new_store(tmp_path)
    bad = _publish(store, thread, "bad", urgent=True)
    good = _publish(store, thread, "healthy")
    source = store.storage.wake_signal_path(bad)
    cause = OSError(errno.EIO, "single synthetic wake read", str(source))
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path == source:
            raise cause
        return original(path, *args, **kwargs)

    # Only this test's derived index, never either original wake or receipt.
    store.storage.wake_task_index_path.unlink()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read)
        with pytest.raises(DataCorruptionError) as failed:
            store.wakes.recover_task_responsibility_index()
    assert failed.value.__cause__ is cause and str(source) in str(failed.value)
    return store, thread, good, failed.value


def test_directory_io_does_not_replace_healthy_partial_projection(tmp_path, monkeypatch):
    store, thread, healthy, _ = _partial_index(tmp_path, monkeypatch)
    before, error = store.wakes.task_responsibility_report(thread, "healthy")
    assert before == [{"wake_signal_id": healthy.wake_signal_id, "phase": "published"}] and error
    source = store.storage.wake_signal_path(healthy)
    saved = source.read_bytes()
    database = store.storage.wake_task_index_path
    before_inode = database.stat().st_ino
    receipts = store.storage.wake_dedupe_dir
    old_scan = publication.os.scandir
    cause = OSError(errno.EIO, "synthetic receipt directory enumeration", str(receipts))

    def scan(path):
        if path == receipts:
            raise cause
        return old_scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(publication.os, "scandir", scan)
        with pytest.raises(OSError) as failed:
            store.wakes.recover_task_responsibility_index()
    assert failed.value is cause and source.read_bytes() == saved
    after, partial = store.wakes.task_responsibility_report(thread, "healthy")
    assert after == before and partial, (len(before), len(after), database.stat().st_ino != before_inode)
    assert database.stat().st_ino == before_inode
    store.wakes.recover_task_responsibility_index()
    assert store.wakes.task_responsibility_report(thread, "healthy") == (before, None)


def test_wake_source_read_error_exposes_structured_code(tmp_path, monkeypatch):
    store, thread, healthy, error = _partial_index(tmp_path, monkeypatch)
    refs, report = store.wakes.task_responsibility_report(thread, "healthy")
    assert refs == [{"wake_signal_id": healthy.wake_signal_id, "phase": "published"}]
    assert report is not None
    expected = "WAKE_LOCATOR_SOURCE_UNREADABLE"
    assert (getattr(error, "error_code", None), report.get("error_code")) == (expected, expected)
    assert report["message"].startswith(expected) and "[Errno 5]" in report["message"]
    assert isinstance(error.__cause__, OSError) and error.__cause__.errno == errno.EIO
