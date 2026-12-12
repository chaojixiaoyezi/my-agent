"""Tests for dispatch-cut 07a: collaboration_cases tick_page verified read cache."""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.collaboration import history_index as collab_history
from agent_py_agent.agent.collaboration.coordinator import CollaborationCoordinator
from agent_py_agent.agent.collaboration.store import CollaborationStore
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.io import readonly_sqlite, verified_read_cache
from agent_py_agent.agent.runtime_db.recovery_guard import request_runtime_db_recovery


def _make_owner_collab(root: Path):
    conv_dir = root / "conversations"
    collab_dir = root / "collaboration"
    conv_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    collab_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    conv_store = ConversationStore(conv_dir)
    collab_store = CollaborationStore(collab_dir)
    return conv_store, collab_store


def _spy_collab_ro_opens(monkeypatch):
    count = [0]
    real = collab_history.readonly_sqlite_connection

    @contextmanager
    def wrapped(*args, **kwargs):
        count[0] += 1
        with real(*args, **kwargs) as db:
            yield db

    monkeypatch.setattr(collab_history, "readonly_sqlite_connection", wrapped)
    return count


@pytest.mark.parametrize("owner_label", ["local_main", "feishu_user_syn_01"])
def test_collab_tick_page_equivalence_writes_renames_deletions_and_recovery_intent(tmp_path, monkeypatch, owner_label):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    conv_store, collab_store = _make_owner_collab(tmp_path / owner_label)
    coord = CollaborationCoordinator(store=collab_store, conversation_store=conv_store)
    idx = collab_store.history_index
    now = time.time()

    # Empty store -> identical empty decisions on repeated ticks.
    assert coord.tick(now=now, deadline=time.monotonic() + 5.0) == []
    assert coord.tick(now=now + 1.0, deadline=time.monotonic() + 5.0) == []

    # (1) Write an open case -> cache invalidated, tick_page returns the new open case immediately.
    case = collab_store.open_case(
        {
            "title": "synthetic case",
            "summary": "verify invalidation",
            "created_by": "main",
            "now": now - 10.0,
            "thread_id": "",
        }
    )
    _prev, rows, partial, dirty = idx.tick_page(now=now, limits=(1, 1), limit=16, deadline=time.monotonic() + 5.0)
    assert [r[1] for r in rows] == [case.case_id]
    assert partial is False and dirty is False

    # (2) Rename / delete .history-index.sqlite3 -> no stale cached rows returned (partial=True, rows=()).
    backup = idx.path.with_name(".history-index.sqlite3.bak")
    os.replace(idx.path, backup)
    for suf in ("-wal", "-shm", "-journal"):
        p = idx.path.with_name(idx.path.name + suf)
        p.unlink(missing_ok=True)
    _prev2, rows2, partial2, _dirty2 = idx.tick_page(now=now, limits=(1, 1), limit=16, deadline=time.monotonic() + 5.0)
    assert rows2 == () and partial2 is True

    # Restore DB, warm cache, then test deletion -> returns partial=True, rows=().
    os.replace(backup, idx.path)
    _prev3, rows3, _p3, _d3 = idx.tick_page(now=now, limits=(1, 1), limit=16, deadline=time.monotonic() + 5.0)
    assert [r[1] for r in rows3] == [case.case_id]

    # (3) Pending recovery intent on .history-index.sqlite3 invalidates cached page -> raises recovery_pending.
    request_runtime_db_recovery(idx.path, reason="synthetic_test_intent")
    with pytest.raises(readonly_sqlite.ProjectionReadUnavailableError) as exc_info:
        idx.tick_page(now=now, limits=(1, 1), limit=16, deadline=time.monotonic() + 5.0)
    assert exc_info.value.reason == "recovery_pending"


def test_collab_tick_page_no_stale_due_when_now_advances(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    _conv_store, collab_store = _make_owner_collab(tmp_path / "feishu_owner")
    idx = collab_store.history_index
    now = 10_000.0
    case = collab_store.open_case(
        {
            "title": "due check",
            "summary": "test time transition",
            "created_by": "main",
            "now": now - 5.0,
            "thread_id": "",
        }
    )
    sig = idx.case_signature(case.case_id)
    # Record a future check deadline at now + 30.0.
    idx.save_tick_progress(previous=None, cursor=None, checks=[(case.case_id, sig, now + 30.0)], limits=(1, 1))

    # Before deadline: due flag must be 0.
    _, rows_before, _, _ = idx.tick_page(now=now + 10.0, limits=(1, 1), limit=16, deadline=time.monotonic() + 5.0)
    assert len(rows_before) == 1 and rows_before[0][4] == 0

    # After deadline (same unchanged DB!): due flag MUST flip to 1 even from cached raw rows!
    _, rows_after, _, _ = idx.tick_page(now=now + 35.0, limits=(1, 1), limit=16, deadline=time.monotonic() + 5.0)
    assert len(rows_after) == 1 and rows_after[0][4] == 1


def test_collab_tick_page_regression_guard_steady_zero_opens(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    conv_store, collab_store = _make_owner_collab(tmp_path / "local_main")
    coord = CollaborationCoordinator(store=collab_store, conversation_store=conv_store)
    now = time.time()

    # Warm verified read cache once.
    assert coord.tick(now=now, deadline=time.monotonic() + 5.0) == []

    # Steady unchanged .history-index.sqlite3 must perform 0 readonly SQLite opens.
    opens = _spy_collab_ro_opens(monkeypatch)
    assert coord.tick(now=now + 1.0, deadline=time.monotonic() + 5.0) == []
    assert opens[0] == 0, f"expected 0 readonly SQLite opens on steady collaboration tick, got {opens[0]}"
