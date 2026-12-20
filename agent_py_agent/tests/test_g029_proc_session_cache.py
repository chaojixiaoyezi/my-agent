"""单一合成 owner：截止续扫的缓存只保留仍有业务用途的正文。"""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import process_session_store as storage
from agent_py_agent.tests.test_process_session_store import _running

_TARGET = {"store_root": "/conversations", "thread_id": "thread-a", "task_id": "task-a", "run_id": "run-a"}
_EXIT = {"status": "exited", "finished_at": 8.0, "exit_code": 0}


def _put(store, record, old):
    path = store.record_path(record["session_id"])
    path.write_text(json.dumps(record), encoding="utf-8")
    os.utime(path, (old, old))


def _business_records():
    return [
        _running("bg-z-active"),
        _running("bg-z-outbox", **_EXIT, completion_target=_TARGET, completion_notice_id="notice",
                 completion_notification_status="pending"),
        _running("bg-z-pending", **_EXIT, completion_target=_TARGET),
    ]


def _resident(store):
    entries = storage._process_record_files(store.root).entries
    bodies = [entry[1] for entry in entries.values() if isinstance(entry[1], dict)]
    projection = storage._lookup_process_records_projection(store.root)
    if projection is not None:
        bodies.extend(projection.records)
        bodies.extend(projection.active_records)
        bodies.extend(projection.pending_records)
    return len(entries), len({id(record) for record in bodies}), len({
        record["session_id"] for record in bodies if record["session_id"].startswith("bg-old-")
    })


def test_settled_bodies_are_not_resident_during_or_after_sliced_scan(tmp_path, monkeypatch):
    store = storage.ProcessSessionStore(tmp_path)
    old = time.time() - 10
    for i in range(5000):
        _put(store, _running(f"bg-old-{i:04d}", **_EXIT, **(
            {"completion_target": _TARGET, "completion_notice_id": "delivered"} if i % 2 else {}
        )), old)
    for record in _business_records():
        _put(store, record, old)
    os.utime(store.root, (old, old))
    clock = [0]
    original = storage.read_process_record

    def read(root, sid):
        clock[0] += 1
        return original(root, sid)

    monkeypatch.setattr(storage, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(storage, "read_process_record", read)
    snapshots = []
    for _ in range(5):
        rows, errors = store._scan_records_projection(pending_only=True, scan_budget={"max_ms": 1_000_000})
        assert not rows and [error["reason"] for error in errors] == ["deadline"]
        assert storage._lookup_process_records_projection(store.root) is None
        snapshots.append(_resident(store))
    _, errors = store._scan_records_projection(pending_only=True, scan_budget={"max_ms": 1_000_000})
    assert errors == [] and clock[0] == 5003
    snapshots.append(_resident(store))
    assert snapshots == [(n, 0, 0) for n in range(1000, 5001, 1000)] + [(5003, 3, 0)]


@pytest.mark.parametrize("first", ["active", "pending", "full"])
def test_query_modes_and_history_still_return_owned_complete_records(tmp_path, first):
    store = storage.ProcessSessionStore(tmp_path)
    old = time.time() - 10
    raw = [_running("bg-old-0", **_EXIT, command="historical command"), *_business_records()]
    for row in raw:
        _put(store, row, old)
    os.utime(store.root, (old, old))
    saved = {p.name: p.read_bytes() for p in store.root.glob("bg-*.json")}
    expected = [storage.validate_process_record(row) for row in raw]

    def query(mode):
        if mode == "pending":
            report = store.list_pending_completion_records_report(task_id="task-a")
            assert not report.load_errors
            return report.records
        rows, errors = store.list_records(active_only=mode == "active")
        assert not errors
        return rows

    by_mode = {"full": expected, "active": [expected[1]], "pending": [expected[3]]}
    for mode in (first, "active", "pending", "full", "full"):
        rows = query(mode)
        assert rows == by_mode[mode]
        rows[0]["access_scope"]["conversation_id"] = "caller-copy"
    assert store.list_pending_completion_records_report(task_id="other").records == []
    assert store.load("bg-old-0").record == expected[0]
    assert {p.name: p.read_bytes() for p in store.root.glob("bg-*.json")} == saved


def test_full_history_finishes_across_deadlines_and_releases_settled_bodies(tmp_path, monkeypatch):
    store = storage.ProcessSessionStore(tmp_path)
    old = time.time() - 10
    originals = [_running(f"bg-old-{i:04d}", **_EXIT) for i in range(5000)] + _business_records()
    for row in originals:
        _put(store, row, old)
    os.utime(store.root, (old, old))
    clock, reads = [0], []
    original_read = storage.read_process_record

    def read(root, sid):
        clock[0] += 1
        reads.append(sid)
        return original_read(root, sid)

    monkeypatch.setattr(storage, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(storage, "read_process_record", read)
    budget = {"max_ms": 1_000_000}
    paused = []
    for _ in range(5):
        rows, errors = store._scan_records_projection(scan_budget=budget)
        assert not rows and [error["reason"] for error in errors] == ["deadline"]
        assert storage._lookup_process_records_projection(store.root) is None
        paused.append(_resident(store))

    rows, errors = store._scan_records_projection(scan_budget=budget)
    assert not errors, errors
    assert rows == [storage.validate_process_record(row) for row in originals]
    assert reads == [row["session_id"] for row in originals]
    assert paused == [(n, n, n) for n in range(1000, 5001, 1000)]
    assert _resident(store) == (5003, 3, 0)


def test_hot_queries_neither_inflate_nor_resurrect_paused_history(tmp_path, monkeypatch):
    store = storage.ProcessSessionStore(tmp_path)
    old = time.time() - 10
    originals = [_running(f"bg-old-{i}", **_EXIT) for i in range(3)] + _business_records()
    for row in originals:
        _put(store, row, old)
    os.utime(store.root, (old, old))
    expected = [storage.validate_process_record(row) for row in originals]
    clock = [0]
    original_read = storage.read_process_record

    def read(root, sid):
        if sid == "bg-old-0":
            clock[0] += 1
        return original_read(root, sid)

    monkeypatch.setattr(storage, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(storage, "read_process_record", read)
    rows, errors = store._scan_records_projection(scan_budget={"max_ms": 1000})
    assert not rows and [error["reason"] for error in errors] == ["deadline"]
    before_hot = _resident(store)
    assert store.list_records(active_only=True) == ([expected[3]], [])
    pending = store.list_pending_completion_records_report(task_id="task-a")
    assert (pending.records, pending.load_errors) == ([expected[-1]], [])
    after_hot = _resident(store)

    publish = storage._store_process_record_files

    def paused_publish(*args, **kwargs):
        # 热读已拿到旧表，完整历史恰好先发表；随后热读不得把先前暂停的正文写回。
        monkeypatch.setattr(storage, "_store_process_record_files", publish)
        assert store._scan_records_projection(scan_budget={"max_ms": 1000}) == (expected, [])
        publish(*args, **kwargs)

    monkeypatch.setattr(storage, "_store_process_record_files", paused_publish)
    hot, errors = store._scan_records_projection(active_only=True, scan_budget={"max_ms": 1000})
    assert not errors and [row for row in hot if row["status"] == "running"] == [expected[3]]
    assert before_hot == (1, 1, 1)
    assert after_hot == (6, 4, 1)
    assert _resident(store) == (6, 3, 0)
