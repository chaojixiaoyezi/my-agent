"""会话清理借用现有的试锁预算，一笔交清关联记录。"""

import time

import pytest

from agent_py_agent.agent.conversation import ConversationStore, ledger_gc
from agent_py_agent.agent.conversation.store_ledger_retention import _LedgerPass
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    owner = home_paths(tmp_path).owner_home_dir
    with kept_files.writable_process_scope(True):
        store = ConversationStore(owner / "conversations")
        try:
            thread = store.threads.create(owner_id="local/main")
            waits = []
            begin = kept_files._begin_write

            def observe(conn, db_path, wait_ms, *, observe_wait=False):
                waits.append(wait_ms)
                return begin(conn, db_path, wait_ms, observe_wait=observe_wait)

            monkeypatch.setattr(kept_files, "_begin_write", observe)
            scope = _LedgerPass(store.storage, time.time() + 365 * 86400, lambda operation: operation(), owner=owner)
            yield store, thread, scope, waits
        finally:
            kept_files.close_connections(owner, scope="user")


def test_settled_claim_retires_without_waiting(ledger):
    store, thread, scope, waits = ledger
    row = store.claims.acquire({"thread_id": thread.thread_id, "task_id": "gateway:q"})
    store.claims.finish({"thread_id": thread.thread_id, "claim_id": row["claim_id"], "status": "finished"})
    path = store.storage.background_claim_path(thread.thread_id)
    found = ledger_gc.settled_claim(store, path, scope.now)
    assert found is not None
    waits.clear()
    assert ledger_gc.retire_settled_thread(store, path, found, current=scope.now, owner_root=scope.owner) >= 1
    assert waits == [0]


def test_handled_wake_retires_without_waiting(ledger):
    store, thread, scope, waits = ledger
    signal = store.wakes.raise_signal({"thread_id": thread.thread_id, "summary": "通知"})
    assert store.wakes.mark_handled(signal.wake_signal_id)
    waits.clear()
    assert scope.handled(signal.wake_signal_id + ".json") == "retired"
    assert waits == [0]
    assert scope.result["deleted_items"] == 1


def test_guidance_retires_with_its_references_without_waiting(ledger):
    store, thread, scope, waits = ledger
    store.guidance.append_once({"target_type": "thread", "target_id": thread.thread_id, "message": "补充",
                                "metadata": {"expected_turn_id": "turn"}}, dedupe_key="entry")
    store.guidance.recovery.reject_pending("turn")
    path = store.storage.guidance_dedupe_path("entry")
    waits.clear()
    assert scope.guidance(path.name, {thread.thread_id}, lambda receipt: True) == "retired"
    assert waits == [0]
    assert scope.result["deleted_items"] == 2
