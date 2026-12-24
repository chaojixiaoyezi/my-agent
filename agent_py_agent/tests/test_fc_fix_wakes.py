"""普通用户的后台完成、定位页和唤醒通知回归。"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import run_intent_index as intents
from agent_py_agent.agent.conversation import store_ledger_retention as retention
from agent_py_agent.agent.conversation import store_observations as observations
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.process_events import owner_has_pending_process_completions
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.owner_wake_discovery import existing_conversation_store_roots
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.agent.user_space import kept_files, wake_ledger_pack
from agent_py_agent.tests.kept_helpers import kept_exists, put_kept
from agent_py_agent.tests.test_process_session_store import _running


def _store(tmp_path, owner_id):
    root = tmp_path / "owners" / owner_id / "workspace/runtime/workspaces/wake-tests/conversations"
    root.mkdir(parents=True)
    store = ConversationStore(root)
    return store, store.threads.create(owner_id=owner_id, title="ordinary wake").thread_id


def test_owner_sees_completion_created_after_an_empty_read(tmp_path):
    owner = tmp_path / "owner"
    owner.mkdir()
    root = process_session_store_root(owner, owner)
    assert not owner_has_pending_process_completions(owner)
    staging = tmp_path / "ordinary-writer"
    target = {"store_root": str(owner), "thread_id": "thread-a", "task_id": "task-a", "run_id": "run-a"}
    ProcessSessionStore(staging).write(_running("bg-complete", status="exited", finished_at=100000.0,
                                               exit_code=0, completion_target=target))
    root.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(root)  # 模拟另一写者提交；不经过读者这边的进程内状态。
    assert owner_has_pending_process_completions(owner)

def test_unkeyed_publication_preserves_the_callers_wait_budget(tmp_path, monkeypatch):
    store, thread = _store(tmp_path, "local/main")
    store.wakes.raise_signal({"thread_id": thread, "summary": "prime"})
    original = kept_files.transaction
    seen = []

    @contextmanager
    def record(*args, **kwargs):
        seen.append(kwargs.get("wait_ms"))
        with original(*args, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(kept_files, "transaction", record)
    for blocking, budget in ((False, 0), (True, None)):
        seen.clear()
        result = store.wakes.raise_signal({"thread_id": thread, "summary": "ordinary"}, blocking=blocking)
        assert result.thread_id == thread
        assert seen and seen[0] == budget

def test_receipt_read_budget_and_revision_delete_do_not_load_body(tmp_path, monkeypatch):
    store, _ = _store(tmp_path, "local/main")
    path = store.storage.wake_queue_dir / "handled" / "wake-receipt.json"
    put_kept(path, {"summary": "receipt"})
    stat = kept_files.stat_file(path)
    lane = retention._LedgerPass(store.storage, 0, None, budget=SimpleNamespace(remaining_ms=lambda: 100, max_bytes=0))
    monkeypatch.setattr(kept_files, "read_with_stat", lambda *a, **kw: pytest.fail("unbudgeted body read"))
    with pytest.raises(retention._SliceEnd):
        lane.read(path, "receipt")
    put_kept(path, {"summary": "new receipt"})
    with pytest.raises(retention._Keep, match="changed"):
        lane.unlink(path, stat)
    assert kept_exists(path)
    lane.unlink(path, kept_files.stat_file(path))
    assert not kept_exists(path)

def test_paired_publication_holds_one_observation_lock_before_write(tmp_path, monkeypatch):
    store, thread = _store(tmp_path, "local/main")
    store.observations.append({"thread_id": thread, "event_type": "child_finished", "summary": "initial"})
    original_guard = observations._in_process_observation_guard
    original_tx = publication._runtime_wake_write_tx
    trace = []

    @contextmanager
    def guard(*args, **kwargs):
        with original_guard(*args, **kwargs):
            trace.append("observation")
            yield

    @contextmanager
    def write(*args, **kwargs):
        trace.append("write")
        with original_tx(*args, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(observations, "_in_process_observation_guard", guard)
    monkeypatch.setattr(publication, "_runtime_wake_write_tx", write)
    first, wake = store.wakes.append_observation(
        {"thread_id": thread, "event_type": "child_finished", "summary": "ordinary"},
        {"thread_id": thread, "dedupe_key": "one-result"},
    )
    assert first.wake_signal_id == wake.wake_signal_id
    assert trace.count("observation") == 1
    assert trace.index("observation") < trace.index("write")

def test_export_distinguishes_active_empty_from_never_used(tmp_path):
    owner = tmp_path / "owners/local/main"
    assert intents.export_runtime_fact_locators(owner) == []
    with kept_files.transaction(owner, scope="user") as conn:
        kept_files._bump_family_changes_in_tx(conn, intents._LOCATOR_MARKER_FAMILY.name)
    (page,) = intents.export_runtime_fact_locators(owner)
    assert json.loads(page.read_text()) == {"schema_version": "run_intent_locator.v1", "entries": []}
    assert not kept_files.is_name_marked(owner, intents._LOCATOR_MARKER_FAMILY.name)

def test_planning_cursor_reads_bounded_key_pages(tmp_path, monkeypatch):
    store, thread = _store(tmp_path, "local/main")
    expected = {store.wakes.raise_signal({"thread_id": thread}).wake_signal_id for _ in range(5)}
    list_page = kept_files.listing_page
    reads = []

    def record(directory, pattern, *, after, limit):
        reads.append((directory.name, after, limit))
        return list_page(directory, pattern, after=after, limit=limit)

    monkeypatch.setattr(kept_files, "listing", lambda *a, **kw: pytest.fail("whole-directory listing"))
    monkeypatch.setattr(kept_files, "listing_page", record)
    cursor = store.wakes.planning_pending_cursor()
    seen = []
    while not cursor.done:
        seen.extend(w.wake_signal_id for w in cursor.page(limit=2, deadline=time.monotonic() + 10))
    assert sorted(seen) == sorted(expected)
    assert reads and max(n for _, _, n in reads) == 2
    assert any(after for _, after, _ in reads)

def test_outer_commit_retires_the_original_locator_only_after_new_rows_exist(tmp_path):
    owner = tmp_path / "owners/local/main"
    facts = owner / "memory_archive/runtime_facts"
    put_kept(facts / "new/task.json", {"run_id": "new"})
    page = intents._locator_path(facts)
    page.parent.mkdir(parents=True, exist_ok=True)
    old = {"directory": "old", "request_id": "req", "run_id": "old", "updated_at_ns": 1}
    page.write_text(json.dumps({"schema_version": "run_intent_locator.v1", "entries": [old]}))
    with kept_files.transaction(owner, scope="user"):
        intents.update_locator(facts, "new", {"run_id": "new"}, limit=8, updated_at_ns=2)
        assert page.is_file()
    assert not page.exists()
    rows, errors = intents.read_locator(facts, limit=8)
    assert not errors and [r["directory"] for r in rows] == ["new", "old"]

    reappeared = {**old, "directory": "later", "updated_at_ns": 3}
    page.write_text(json.dumps({"schema_version": "run_intent_locator.v1", "entries": [reappeared]}))
    rows, errors = intents.read_locator(facts, limit=8)
    assert not errors and [r["directory"] for r in rows] == ["later", "new", "old"]
    assert not page.exists()

def test_coverage_reads_use_a_snapshot_and_join_the_retirement_transaction(tmp_path):
    owner = tmp_path / "owners/local/main"
    with kept_files.transaction(owner, scope="user") as writer:
        writer.execute("SELECT 1")
    with publication._runtime_wake_read_conn(owner, blocking=False) as snapshot:
        assert snapshot.in_transaction
        assert snapshot.execute("SELECT count(*) FROM wake_root_locators").fetchone()[0] == 0
    with kept_files.transaction(owner, scope="user") as writer:
        with publication._runtime_wake_read_conn(owner, blocking=False) as snapshot:
            assert snapshot is writer and snapshot.in_transaction
        assert writer.in_transaction

def test_cold_discovery_and_packer_find_db_only_workspaces_once(tmp_path):
    owner = tmp_path / "owners/local/main"
    spaces = owner / "workspace/runtime/workspaces"
    for name in ("physical", "virtual-a", "virtual-b"):
        root = spaces / name / "conversations"
        if name == "physical":
            root.mkdir(parents=True)
        for family in ("handled", "dedupe"):
            put_kept(root / "wake_queue" / family / "wake-fixture.json", {"summary": name})
    assert not (spaces / "virtual-a").exists()
    roots = existing_conversation_store_roots(owner)
    for name in ("physical", "virtual-a", "virtual-b"):
        assert roots.count(spaces / name / "conversations") == 1
    page = wake_ledger_pack._Page(owner, 0, time.monotonic() + 30, 0, None)
    found, cursor, done = [], {}, False
    while not done:
        names, cursor, done, _ = wake_ledger_pack._next_space(page, cursor)
        found.extend(names)
    assert sorted(found) == ["physical", "virtual-a", "virtual-b"]
