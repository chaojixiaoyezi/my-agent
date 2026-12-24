from __future__ import annotations

import multiprocessing
import os
import sqlite3
import threading
from contextlib import ExitStack, closing

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore


def new_owner(root):
    owner_root = root / "owners" / "local" / "main"
    store = ConversationStore(owner_root / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "channel": "internal"})
    return owner_root, store, store.model_usage, thread.thread_id


def append(usage, thread_id, event_id):
    return usage.append_once({
        "event_id": event_id, "thread_id": thread_id, "request_id": event_id, "now": 1000,
        "model_calls": {"schema": "model_call_summary.v1", "total_tokens": 3, "cost_usd": 0.125},
    })


def finish(usage):
    assert usage.wait_window_sources(timeout=10)
    report = usage.prepare_window_sources(limit=16)
    assert report["coverage"] == "complete", report


def counts(prefix):
    return sum(thread.name.startswith(prefix) for thread in threading.enumerate())


def test_busy_sources_share_bounded_workers_and_other_owner_progresses(tmp_path):
    held = [new_owner(tmp_path / f"held-{number}") for number in range(5)]
    _peer_owner, _peer_store, peer, peer_id = new_owner(tmp_path / "peer")
    with ExitStack() as locks:
        for owner_root, _store, _usage, _thread_id in held:
            db_path = owner_root / "runtime.db"
            conn = locks.enter_context(closing(sqlite3.connect(str(db_path))))
            conn.execute("BEGIN IMMEDIATE")
        append(peer, peer_id, "peer")
        assert peer.wait_window_sources(10)
        assert [row[0] for row in peer.window_source_plan().rows()] == [peer_id]
        assert counts("usage-source-drain") == 0
    for _owner_root, _store, usage, thread_id in held:
        append(usage, thread_id, "held")
        finish(usage)
        assert usage.summary(thread_id)["event_count"] == 1
    assert counts("usage-source-drain") == 0


def test_memory_queue_overflow_keeps_authoritative_facts_and_replays(tmp_path):
    _owner_root, _store, usage, thread_id = new_owner(tmp_path / "owner")
    for position in range(4):
        append(usage, thread_id, f"once-{position}")
    finish(usage)
    replayed = append(usage, thread_id, "once-0")
    assert replayed.event_id == "once-0"
    finish(usage)
    rows = list(usage._exact_events(thread_id))
    assert [row.event_id for row in rows] == [f"once-{index}" for index in range(4)]
    assert [row.model_calls["cost_usd"] for row in rows] == [0.125] * 4
    assert usage.summary(thread_id)["event_count"] == 4


def _process_with_unfinished_projection(root, acknowledgement):
    _owner_root, _store, usage, thread_id = new_owner(root)
    append(usage, thread_id, "durable")
    acknowledgement.send(thread_id)
    acknowledgement.close()
    os._exit(0)


def test_exit_with_unfinished_projection_is_replayed_from_durable_source(tmp_path):
    root = tmp_path / "shared"
    context = multiprocessing.get_context("fork" if hasattr(os, "fork") else "spawn")
    reply, acknowledgement = context.Pipe(duplex=False)
    with reply, acknowledgement:
        child = context.Process(target=_process_with_unfinished_projection, args=(root, acknowledgement))
        child.start()
        acknowledgement.close()
        try:
            assert reply.poll(30), "child did not finish durable append"
            confirmed_thread = reply.recv()
            child.join(10)
            assert child.exitcode == 0
        finally:
            if child.is_alive():
                child.terminate()
                child.join(5)
            child.close()
    _owner_root, _store, usage, thread_id = new_owner(root)
    assert confirmed_thread == thread_id
    finish(usage)
    assert [row[0] for row in usage.window_source_plan().rows()] == [thread_id]
    [row] = list(usage._exact_events(thread_id))
    assert row.event_id == "durable" and row.model_calls["cost_usd"] == 0.125
    assert usage.summary(thread_id)["event_count"] == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_fork_rebinds_inherited_store_on_first_child_append(tmp_path):
    _owner_root, _store, usage, thread_id = new_owner(tmp_path)
    append(usage, thread_id, "parent")
    finish(usage)

    def publish_after_fork():
        append(usage, thread_id, "child")
        finish(usage)

    process = multiprocessing.get_context("fork").Process(target=publish_after_fork)
    process.start()
    try:
        process.join(15)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        process.close()
    assert [row.event_id for row in usage._exact_events(thread_id)] == ["parent", "child"]
