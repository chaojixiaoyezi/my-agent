"""所有者用量账本的并行写入、锁等待、冲突拒绝及保留恢复行为验证。"""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import Context
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_s2_9_usage_index_connection_lifetime import _request


def _store(root, count):
    owner_home = root / "owners" / "local" / "main"
    store = ConversationStore(owner_home / "conversations")
    threads = [store.threads.create(canonical_user_id=f"user-{number}").thread_id for number in range(count)]
    return store.model_usage, threads, owner_home


def test_one_database_scopes_parallel_writes_and_windows(tmp_path):
    usage, thread_ids, owner_home = _store(tmp_path / "owner", 10)
    start = threading.Barrier(len(thread_ids))

    def write(number, thread_id):
        start.wait(timeout=10)
        events = [usage.append_once(_request(thread_id, ordinal)) for ordinal in range(number + 1)]
        assert usage.summary(thread_id)["event_count"] == len(events)
        report, errors = usage.events_window_report(thread_id, since=0, until=100)
        assert not errors and list(report) == events

    with ThreadPoolExecutor(max_workers=len(thread_ids)) as pool:
        futures = [Context().run(pool.submit, write, number, thread_id)
                   for number, thread_id in enumerate(thread_ids)]
        for future in futures:
            future.result(timeout=30)

    db = runtime_db_path(owner_home)
    assert db.is_file()
    assert list(usage._directory.glob("*.sqlite3")) == []
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        counts = dict(conn.execute("SELECT thread_id, count(*) FROM model_usage_events GROUP BY thread_id"))
    assert counts == {thread_id: number + 1 for number, thread_id in enumerate(thread_ids)}


def test_window_read_waits_out_a_transient_exclusive_holder(tmp_path):
    usage, [thread_id], owner_home = _store(tmp_path / "owner", 1)
    events = [usage.append_once(_request(thread_id, ordinal)) for ordinal in range(3)]
    db = runtime_db_path(owner_home)
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    release = threading.Timer(0.5, holder.close)
    try:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0)) as probe:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                probe.execute("SELECT count(*) FROM sqlite_master").fetchone()
        release.start()
        report, errors = usage.events_window_report(thread_id, since=0, until=100)
        assert not errors and list(report) == events
    finally:
        release.cancel()
        if release.ident is not None:
            release.join()
        holder.close()


def test_duplicate_and_projection_rebuild_preserve_billing(tmp_path):
    left, [left_id], left_home = _store(tmp_path / "left", 1)
    right, [right_id], right_home = _store(tmp_path / "right", 1)
    event = left.append_once(_request(left_id, 1))
    assert left.append_once(_request(left_id, 1)) == event
    conflict = {**_request(left_id, 2), "event_id": event.event_id, "request_id": "changed"}
    with pytest.raises(DataCorruptionError, match="reused with different input"):
        left.append_once(conflict)
    right.append_once(_request(right_id, 1))
    before = left.summary(left_id)
    assert before["event_count"] == 1
    first, second = runtime_db_path(left_home), runtime_db_path(right_home)
    assert first != second and first.is_file() and second.is_file()
    assert left.summary(left_id) == before
    assert left.events_report(left_id) == ([event], [])
    assert right.summary(right_id)["event_count"] == 1


def test_retention_restore_uses_canonical_ledger_without_moving_owner_db(tmp_path):
    from agent_py_agent.agent.memory_store.retention_apply import execute_retention_plan
    from agent_py_agent.tests.test_b4_gpt_retention_curator_dependency import _execute_restore
    from agent_py_agent.tests.test_mem_wave1_s4_bounded_reads_retention import (
        _NOW,
        _ROWS,
        _old_thread,
        _plan_all,
        _retention_owner,
        _write_curator_state,
    )

    home, service = _retention_owner(tmp_path, profile="")
    service.config.retention_scan_slice_ms = 5000
    thread, rows = _old_thread(home, _ROWS)
    store = ConversationStore(home.owner_home_dir / "conversations")
    usage = store.model_usage
    survivor = store.threads.create(canonical_user_id="survivor").thread_id
    usage.append_once(_request(thread.thread_id, 1))
    usage.append_once(_request(survivor, 1))
    _write_curator_state(home, {thread.thread_id: rows[-1].message_id})
    db = runtime_db_path(home.owner_home_dir)
    plan, [action], _ = _plan_all(service)
    assert db not in action.related_paths
    result = execute_retention_plan(home=home, candidates=service.candidates, now=_NOW, config=service.config,
                                    plan=replace(plan, actions=(action,)))
    assert [item.status for item in result.actions] == ["trashed"]
    assert db.exists()
    tombstone = json.loads((action.destination / "tombstone.json").read_text(encoding="utf-8"))
    assert tombstone["usage_rows"]["state"] == "witnessed"
    assert tombstone["usage_rows"]["count"] == 1

    service.config.memory_curator_model_profile = "aux-profile"
    home.owner_audit_dir.mkdir(parents=True, exist_ok=True)
    (home.owner_audit_dir / "late.jsonl").write_text(json.dumps({
        "event_id": "late", "thread_id": thread.thread_id, "created_at": _NOW.isoformat(),
    }) + "\n", encoding="utf-8")
    plan, _, _ = _plan_all(service)
    result = _execute_restore(home, service, plan, action)
    assert [item.status for item in result.actions] == ["restored"], result.errors
    assert usage.summary(thread.thread_id)["event_count"] == 1
    assert usage.summary(survivor)["event_count"] == 1
