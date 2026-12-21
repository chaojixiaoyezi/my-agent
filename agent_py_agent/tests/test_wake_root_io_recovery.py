from __future__ import annotations

import errno
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.runtime_errors import DataCorruptionError


def _new_store(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "wake-live-local", "now": 10.0})
    return store, thread.thread_id


def _publish(store, thread, task, *, urgent=False):
    store.tasks.bind({"thread_id": thread, "task_id": task, "now": 20.0})
    return store.wakes.raise_signal({
        "thread_id": thread,
        "urgency": "urgent" if urgent else "normal",
        "reason": "session_task",
        "dedupe_key": f"session_task:{task}:dispatch",
        "retain_handled": True,
        "metadata": {"session_task_id": task},
    })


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
