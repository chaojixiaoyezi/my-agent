"""同一合成会话户：普通丢件的真实覆盖事实与取消时的目录句柄。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.scheduler import watchdog


def _own_store(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "synthetic-owner", "channel": "internal",
        "channel_conversation_id": "ordinary-wake", "channel_user_id": "synthetic-owner",
    })
    return store, thread.thread_id


def _publish(store, thread, task, *, receipt=False):
    request = {
        "thread_id": thread, "reason": "session_task", "urgency": "normal",
        "metadata": {"session_task_id": task},
    }
    if receipt:
        request.update(dedupe_key=f"session_task:{task}:dispatch", retain_handled=True)
    signal = store.wakes.raise_signal(request)
    return signal, (store.storage.wake_dedupe_path(thread, signal.dedupe_key) if receipt
                    else store.storage.wake_signal_path(signal))


@pytest.mark.parametrize("source", ["queue", "receipt"])
def test_published_member_disappears_before_read_and_persisted_coverage_is_unknown(
    tmp_path, monkeypatch, capsys, source,
):
    store, thread = _own_store(tmp_path)
    _signal, lost_path = _publish(store, thread, "lost-member", receipt=source == "receipt")
    healthy, _ = _publish(store, thread, "healthy-peer")
    storage = store.storage
    storage.wake_task_index_path.unlink()
    original_read = Path.read_text
    removed = []

    def remove_before_actual_read(path, *args, **kwargs):
        if path == lost_path and not removed:
            path.unlink()
            removed.append(path)
        return original_read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", remove_before_actual_read)
        reopened = ConversationStore(storage.root)
    assert removed == [lost_path] and not lost_path.exists()
    uri = storage.wake_task_index_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as sqlite:
        (coverage,) = sqlite.execute("SELECT value FROM metadata WHERE key='coverage'").fetchone()
    assert coverage == "unknown"

    rows, issue = reopened.wakes.task_responsibility_report(thread, "not-registered")
    assert rows == [] and issue is not None
    assert issue["category"] == "data_corruption"
    assert issue["message"].startswith(f"WAKE_LOCATOR_SOURCE_UNREADABLE record={lost_path.stem}")
    assert "task wake record missing during rebuild" in issue["message"]
    assert issue["corruption"]["record_key"] == lost_path.stem
    assert reopened.wakes.task_responsibility_report(thread, "healthy-peer")[0] == [
        {"wake_signal_id": healthy.wake_signal_id, "phase": "published"},
    ]
    with capsys.disabled():
        print(f"ORDINARY_MISSING source={source} coverage={coverage} "
              "diagnostic=WAKE_LOCATOR_SOURCE_UNREADABLE healthy_peer=present")


def test_cancel_closes_the_actual_dedupe_directory_even_while_traceback_is_retained(
    tmp_path, monkeypatch, capsys,
):
    store, thread = _own_store(tmp_path)
    _signal, receipt = _publish(store, thread, "pending-task", receipt=True)
    storage = store.storage
    storage.wake_task_index_path.unlink()
    original_scan, original_read = os.scandir, Path.read_text
    entered, closed = [], []
    interruption = KeyboardInterrupt()

    class ObservedDirectory:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            entered.append(receipt.parent)
            return self

        def __exit__(self, *args):
            closed.append(receipt.parent)
            return self.stream.__exit__(*args)

        def __iter__(self):
            return iter(self.stream)

    def scandir(path):
        stream = original_scan(path)
        return ObservedDirectory(stream) if path == receipt.parent else stream

    def interrupt_only_this_receipt(path, *args, **kwargs):
        if path == receipt:
            raise interruption
        return original_read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(publication.os, "scandir", scandir)
        patch.setattr(Path, "read_text", interrupt_only_this_receipt)
        with pytest.raises(KeyboardInterrupt) as caught:
            ConversationStore(storage.root)
    assert caught.value is interruption
    assert entered == [receipt.parent]
    with capsys.disabled():
        print(f"CANCEL_DIRECTORY entered={len(entered)} closed={len(closed)} traceback_retained=True")
    assert closed == entered
    restarted = ConversationStore(storage.root)
    assert publication._task_index_coverage(restarted.storage) == "complete"


def test_unreadable_source_keeps_the_parse_cause_out_of_the_persisted_watchdog_packet(tmp_path, capsys):
    store, thread = _own_store(tmp_path)
    _signal, path = _publish(store, thread, "interrupted-writer")
    path.write_text("{", encoding="utf-8")
    store.storage.wake_task_index_path.unlink()
    with pytest.raises(DataCorruptionError) as caught:
        store.wakes.recover_task_responsibility_index()
    assert isinstance(caught.value.__cause__, json.JSONDecodeError)
    assert caught.value.record_key == path.stem and str(path) in str(caught.value)

    pending = watchdog.defer_read({"check_at": 50.0}, 51.0, caught.value)
    with capsys.disabled():
        print(f"WATCH_REASON type={type(pending['reason_code']).__name__} cause=JSONDecodeError")
    assert json.loads(json.dumps(pending)) == pending
    assert isinstance(pending["reason_code"], str) and pending["state"] == "unknown"
