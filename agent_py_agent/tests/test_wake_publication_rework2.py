from __future__ import annotations

import errno
import gc
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.runtime_errors import DataCorruptionError


def _store(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "wake-rework"})
    return store, thread.thread_id


def _publish(store, thread, task, *, urgency="normal", dedupe=False):
    return store.wakes.raise_signal({
        "thread_id": thread, "reason": "session_task", "urgency": urgency,
        "metadata": {"session_task_id": task},
        **({"dedupe_key": f"review:{task}", "retain_handled": True} if dedupe else {}),
    })


def _recovery_cursor(store):
    uri = store.storage.wake_task_index_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        assert dict(conn.execute("SELECT key,value FROM metadata")) == {
            "schema": "wake-task-locators.v2", "coverage": "unknown",
        }
        return conn.execute("SELECT part,cookie,generation FROM root_upgrade").fetchone()


def test_cold_io_failure_retains_old_v2_cursor_domain(tmp_path, monkeypatch):
    store, thread = _store(tmp_path)
    bad = _publish(store, thread, "unreadable", urgency="urgent")
    good = _publish(store, thread, "healthy")
    bad_path = store.storage.wake_signal_path(bad)
    original_read = Path.read_text
    cause = OSError(errno.EIO, "synthetic ordinary wake read")

    def fail_one_read(path, *args, **kwargs):
        if path == bad_path:
            raise cause
        return original_read(path, *args, **kwargs)

    store.storage.wake_task_index_path.unlink()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", fail_one_read)
        with pytest.raises(DataCorruptionError) as failed:
            store.wakes.recover_task_responsibility_index()
    assert failed.value.__cause__ is cause
    refs, report = store.wakes.task_responsibility_report(thread, "healthy")
    assert refs == [{"wake_signal_id": good.wake_signal_id, "phase": "published"}] and report
    assert _recovery_cursor(store) == (0, "", "")


def test_reopen_does_not_forget_an_earlier_page_failure(tmp_path):
    store, thread = _store(tmp_path)
    early = _publish(store, thread, "early", urgency="urgent")
    late = _publish(store, thread, "late")
    early_path, late_path = (store.storage.wake_signal_path(signal) for signal in (early, late))
    original = json.loads(early_path.read_bytes())
    early_path.write_text("{", encoding="utf-8")
    late_path.write_text("{", encoding="utf-8")
    root = store.storage.root
    store.storage.wake_task_index_path.unlink()

    with pytest.raises(DataCorruptionError):
        publication.advance_root_wake_index(store.storage, limit=8)
    del store
    gc.collect()
    assert str(root.resolve()) not in publication._UNKNOWN_INDEX_REBUILDS
    store = ConversationStore(root, initialize=False)

    faults = []
    for _ in range(8):
        try:
            assert publication.advance_root_wake_index(store.storage, limit=8) is False
        except DataCorruptionError as error:
            faults.append(error.record_key)
    assert late.wake_signal_id in faults
    publication.write_private_json_file_atomic(early_path, original)

    with pytest.raises(DataCorruptionError):
        store.wakes.recover_task_responsibility_index()
    refs, incomplete = store.wakes.task_responsibility_report(thread, "early")
    assert incomplete and late.wake_signal_id in incomplete["message"]
    assert refs == [{"wake_signal_id": early.wake_signal_id, "phase": "published"}]


def test_stable_read_failure_preserves_same_cause_without_growing_outer_traceback(tmp_path, monkeypatch):
    store, thread = _store(tmp_path)
    signal = _publish(store, thread, "broken")
    failing_path = store.storage.wake_signal_path(signal)
    original_read = Path.read_text
    cause = json.JSONDecodeError("synthetic interrupted write", "{", 1)
    source_reads = []

    def fail_one_read(path, *args, **kwargs):
        if path == failing_path:
            source_reads.append(path)
            raise cause
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_one_read)
    store.storage.wake_task_index_path.unlink()
    errors, depths = [], []
    for _ in range(8):
        with pytest.raises(DataCorruptionError) as caught:
            store.wakes.recover_task_responsibility_index()
        error = caught.value
        errors.append(error)
        assert error.__cause__ is cause and str(failing_path) in str(error)
        depth, cursor = 0, error.__traceback__
        while cursor is not None:
            depth, cursor = depth + 1, cursor.tb_next
        depths.append(depth)
    assert source_reads == [failing_path]
    assert len({id(error) for error in errors}) == len(errors)
    assert max(depths[1:]) <= depths[0]


@pytest.mark.parametrize("retained", [16, 128])
def test_nonblocking_recovery_does_not_walk_publication_sidecars(tmp_path, monkeypatch, retained):
    store, thread = _store(tmp_path)
    directory = store.storage.wake_dedupe_dir

    def fail_first_write(path, payload):
        assert path.parent == directory and payload["phase"] == "prepared"
        raise OSError(errno.EIO, "synthetic first receipt write")

    with monkeypatch.context() as patch:
        patch.setattr(publication, "write_private_json_file_atomic_unlocked", fail_first_write)
        for i in range(retained):
            with pytest.raises(OSError, match="synthetic first receipt write"):
                _publish(store, thread, f"task-{i}", dedupe=True)
    entries = tuple(directory.iterdir())
    assert len(entries) == retained and all(item.name.endswith(".json.lock") for item in entries)
    store.storage.wake_task_index_path.unlink()
    original_scan = publication.os.scandir
    visited = []

    class CountedDirectory:
        def __init__(self, scan):
            self.scan = scan

        def __enter__(self):
            self.scan.__enter__()
            return self

        def __exit__(self, *args):
            return self.scan.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.scan)
            visited.append(entry.name)
            return entry

    def scan(path):
        scanned = original_scan(path)
        return CountedDirectory(scanned) if path == directory else scanned

    with monkeypatch.context() as patch:
        patch.setattr(publication.os, "scandir", scan)
        with pytest.raises(BlockingIOError) as deferred:
            store.wakes.recover_task_responsibility_index(blocking=False)
    assert deferred.value.errno == errno.EAGAIN
    assert len(visited) == 1 and not store.storage.wake_task_index_path.exists()
