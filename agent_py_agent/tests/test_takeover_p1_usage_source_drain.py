from __future__ import annotations

import multiprocessing
import os
import threading
import time
from contextlib import ExitStack

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import store_usage
from agent_py_agent.agent.conversation.store import ConversationStore


def new_owner(root):
    store = ConversationStore(root)
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "channel": "internal"})
    return store.model_usage, thread.thread_id


def append(usage, thread_id, event_id):
    return usage.append_once({
        "event_id": event_id, "thread_id": thread_id, "request_id": event_id, "now": 1000,
        "model_calls": {"schema": "model_call_summary.v1", "total_tokens": 3, "cost_usd": 0.125},
    })


def wait_until(predicate, timeout=10):
    until = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < until
        time.sleep(0.005)


def finish(usage):
    assert usage.wait_window_sources(timeout=10)
    for _ in range(32):
        report = usage.prepare_window_sources(limit=16)
        if report["coverage"] == "complete":
            return
    raise AssertionError(report)


def counts(prefix):
    return sum(thread.name.startswith(prefix) for thread in threading.enumerate())


# LLM: S4-1h 起 usage 重试调度器是进程级常驻单线程：空闲宽限取持久池空闲时长（30 s），空闲期间线程仍在，但没有待执行的
#   调用。排空池在测试进程里没有常驻核心，必须全部退场。fork 前与收尾只要求没有在途工作，这与原先“线程全部退场”的意图等价。
# 函数用途: 判断排空池已退场、重试调度器至多一条空闲常驻线程且无待执行调用。
def quiesced():
    return (counts("usage-source-drain") == 0 and counts("usage-source-retry") <= 1
            and not store_usage._USAGE_SOURCE_RETRIES._pending)


def test_busy_sources_share_bounded_workers_and_other_owner_progresses(tmp_path):
    held = [new_owner(tmp_path / f"held-{number}") for number in range(5)]
    peer, peer_id = new_owner(tmp_path / "peer")
    with ExitStack() as locks:
        for usage, thread_id in held:
            locks.enter_context(locked_json_path(usage._source_index().path, blocking=False))
            append(usage, thread_id, "held")
        append(peer, peer_id, "peer")
        assert peer.wait_window_sources(10)
        assert [row[0] for row in peer.window_source_plan().rows()] == [peer_id]
        assert counts("usage-source-drain") <= store_usage.USAGE_SOURCE_DRAIN_WORKERS_COUNT
    for usage, thread_id in held:
        finish(usage)
        assert usage.summary(thread_id)["event_count"] == 1
    wait_until(quiesced)


def test_memory_queue_overflow_keeps_authoritative_facts_and_replays(tmp_path, monkeypatch, caplog):
    usage, thread_id = new_owner(tmp_path / "owner")
    monkeypatch.setattr(store_usage.UsageProjectionCombiner, "_pending_limit", 1)
    index = usage._source_index()
    entered, release = threading.Event(), threading.Event()
    original = store_usage.UsageProjectionCombiner._drain_window

    def pause_once(combiner, repair):
        entered.set()
        assert release.wait(10)
        return original(combiner, repair)

    with monkeypatch.context() as patch:
        patch.setattr(store_usage.UsageProjectionCombiner, "_drain_window", pause_once)
        append(usage, thread_id, "once-0")
        try:
            assert entered.wait(10)
            for position in range(1, 4):
                append(usage, thread_id, f"once-{position}")
            assert any("USAGE_SOURCE_QUEUE_CAPACITY" in record.message for record in caplog.records)
            assert len(list(index.pending_directory.glob("*.json"))) == 4
        finally:
            release.set()
        finish(usage)
    assert not list(index.pending_directory.glob("*.json"))
    replayed = append(usage, thread_id, "once-0")
    assert replayed.event_id == "once-0"
    finish(usage)
    rows = list(usage._exact_events(thread_id))
    assert [row.event_id for row in rows] == [f"once-{index}" for index in range(4)]
    assert [row.model_calls["cost_usd"] for row in rows] == [0.125] * 4
    assert usage.summary(thread_id)["event_count"] == 4


def _process_with_unfinished_projection(root, acknowledgement):
    usage, thread_id = new_owner(root)
    worker_entered = threading.Event()

    def stall(*args, **kwargs):
        worker_entered.set()
        threading.Event().wait(20)

    usage._usage_source_snapshot = stall
    append(usage, thread_id, "durable")
    assert worker_entered.wait(15)
    assert list(usage._source_index().pending_directory.glob("*.json"))
    acknowledgement.send(thread_id)
    acknowledgement.close()
    os._exit(0)


def test_exit_with_unfinished_projection_is_replayed_from_durable_source(tmp_path):
    root = tmp_path / "shared"
    context = multiprocessing.get_context("fork" if hasattr(os, "fork") else "spawn")
    wait_until(quiesced)
    reply, acknowledgement = context.Pipe(duplex=False)
    with reply, acknowledgement:
        child = context.Process(target=_process_with_unfinished_projection, args=(root, acknowledgement))
        child.start()
        acknowledgement.close()
        try:
            assert reply.poll(30), "child did not enter the actual projection worker"
            confirmed_thread = reply.recv()
            child.join(10)
            assert child.exitcode == 0
        finally:
            if child.is_alive():
                child.terminate()
                child.join(5)
            child.close()
    usage, thread_id = new_owner(root)
    assert confirmed_thread == thread_id
    assert list(usage._source_index().pending_directory.glob("*.json"))
    finish(usage)
    assert [row[0] for row in usage.window_source_plan().rows()] == [thread_id]
    [row] = list(usage._exact_events(thread_id))
    assert row.event_id == "durable" and row.model_calls["cost_usd"] == 0.125
    assert usage.summary(thread_id)["event_count"] == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_fork_rebinds_inherited_store_on_first_child_append(tmp_path):
    usage, thread_id = new_owner(tmp_path)
    append(usage, thread_id, "parent")
    finish(usage)
    wait_until(quiesced)
    inherited = usage._usage_combiner

    def publish_after_fork():
        assert usage._usage_combiner is inherited
        append(usage, thread_id, "child")
        assert usage._usage_combiner is not inherited
        assert usage._usage_combiner._pid == os.getpid()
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
    assert usage._usage_combiner is inherited
    assert [row.event_id for row in usage._exact_events(thread_id)] == ["parent", "child"]
