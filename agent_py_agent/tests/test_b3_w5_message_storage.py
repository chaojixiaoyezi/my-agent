"""通过规范消息写口、冷转、Curator 读片及公开诊断复现 W5 回归。"""
from __future__ import annotations

import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from agent_py_agent.agent.conversation import (
    ConversationStore,
    message_cursor,
    message_scan,
    store_messages,
)
from agent_py_agent.agent.io.cursor_cache import CursorCache
from agent_py_agent.agent.memory_store.curator_inputs import CuratorMessageSource, _collect_messages
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.tests.test_rework_r9_conversation_transcript_retention import (
    _owner,
    _rotated_conversation,
)


def _budget(size):
    return RetentionScanBudget(32, size, time.monotonic() + 30)


@pytest.fixture
def stable_files(monkeypatch):
    # 控制粗时间保护窗口，仍使用真实 FD、inode、mtime 和实际 ChangeTime 核对每片。
    monkeypatch.setattr(message_scan.transcript_generation, "ctime_settled", lambda signature: True)
    monkeypatch.setattr("agent_py_agent.agent.conversation.message_cursor_slice.cache_entry_trustworthy",
                        lambda timestamp: True)
    monkeypatch.setattr(message_cursor, "_MESSAGE_CURSORS", CursorCache(512))
    monkeypatch.setattr(message_scan, "_TRANSCRIPT_FRONTIERS", CursorCache(32))


def _count_reads(path, monkeypatch):
    reads, real_open = [], Path.open

    class CountedReader:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def __enter__(self):
            self.inner.__enter__()
            return self

        def __exit__(self, *args):
            return self.inner.__exit__(*args)

        def read(self, size=-1):
            start = self.inner.tell()
            raw = self.inner.read(size)
            reads.append((start, len(raw)))
            return raw

        def readline(self, size=-1):
            start = self.inner.tell()
            raw = self.inner.readline(size)
            reads.append((start, len(raw)))
            return raw

    def opened(target, *args, **kwargs):
        handle = real_open(target, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        return CountedReader(handle) if target == path and mode == "rb" else handle

    monkeypatch.setattr(Path, "open", opened)
    return reads


def test_canonical_append_and_retry_read_only_new_or_target_row(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    thread = store.threads.get_or_create({"canonical_user_id": "w5-owner"})
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "p" * 8192}
    first = store.messages.append_once(request, dedupe_key="first")
    for n in range(40):
        store.messages.append_once(request, dedupe_key=f"existing-{n}")
    path = store.storage.message_path(thread.thread_id)
    reads = _count_reads(path, monkeypatch)
    end = path.stat().st_size
    assert end > 300_000
    for n in range(8):
        reads.clear()
        assert store.messages.append_once(request, dedupe_key="first") == first
        assert sum(size for _, size in reads) < 10_000
        reads.clear()
        store.messages.append_once(request, dedupe_key=f"new-{n}")
        assert sum(size for _, size in reads) < 10_000
        assert not any(start == 0 and size > 1 for start, size in reads)
    with message_scan._DEDUPE_INDEX_LOCK:
        index = message_scan._DEDUPE_INDEX_CACHE[str(path)]
        assert index.scanned_offset == path.stat().st_size
        assert index.prefix.digest() == hashlib.sha256(path.read_bytes()).digest()


def test_rotated_append_reuses_verified_frontier_across_canonical_writes(tmp_path, monkeypatch, stable_files):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch)
    last = json.loads(original.splitlines()[-1])
    request = {"thread_id": thread.thread_id, "role": last["role"], "content": last["content"]}
    retained = store.messages.append_once(request, dedupe_key=last["metadata"]["dedupe_key"])
    assert retained.message_id == last["message_id"]
    reads = _count_reads(path, monkeypatch)
    for number in range(5):
        reads.clear()
        assert store.messages.append_once(request, dedupe_key=last["metadata"]["dedupe_key"]) == retained
        assert sum(size for _, size in reads) < 18_000
        reads.clear()
        store.messages.append_once({**request, "content": "new"}, dedupe_key=f"new-{number}")
        assert sum(size for _, size in reads) < 1_000
        assert not any(start == 0 and size > 1 for start, size in reads)


def test_concurrent_retries_hold_original_commit_across_cache_eviction(tmp_path):
    store = ConversationStore(tmp_path)
    thread = store.threads.get_or_create({"canonical_user_id": "w5-owner"})
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "only one"}
    ready = Barrier(6)

    def append(_):
        ready.wait(timeout=5)
        return store.messages.append_once(request, dedupe_key="one")

    with ThreadPoolExecutor(max_workers=6) as pool:
        entries = tuple(pool.map(append, range(6)))
    assert len({entry.message_id for entry in entries}) == 1
    path = store.storage.message_path(thread.thread_id)
    with message_scan._DEDUPE_INDEX_LOCK:
        message_scan._DEDUPE_INDEX_CACHE.pop(str(path))
    assert store.messages.append_once(request, dedupe_key="one") == entries[0]
    assert path.read_bytes().count(b"\n") == 1


def test_append_index_uses_normalized_persisted_key(tmp_path):
    store = ConversationStore(tmp_path)
    thread = store.threads.get_or_create({"canonical_user_id": "w5-owner"})
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "legacy input"}
    original = store.messages.append({**request, "metadata": {"dedupe_key": {"z": (1,), "a": 2}}})
    key = str({"a": 2, "z": [1]})
    assert store.messages.append_once(request, dedupe_key=key).message_id == original.message_id
    store.messages.append({**request, "metadata": ["legacy metadata"]})
    assert len(store.messages.recent(thread.thread_id)) == 2


@pytest.mark.parametrize("fault", [None, "replace", "final_write"])
def test_frontier_verification_resumes_with_fixed_small_slice(tmp_path, monkeypatch, stable_files, fault):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch, fault=fault)
    rows = [json.loads(line) for line in original.splitlines()]
    manifest = json.loads(path.with_suffix(".manifest.json").read_bytes())
    sealed = manifest.get("old_frontier") or manifest["hot_frontier"]
    size = 20_000
    assert sealed["bytes"] > size
    received = []
    for _ in range(sealed["bytes"] // size + len(rows) + 24):
        allowance = _budget(size)
        result = store.messages.after_slice_report(
            thread.thread_id, after_message_id=rows[-2]["message_id"], limit=1,
            budget=message_scan_budget(allowance))
        assert not result.load_errors
        if allowance.entries == 0:
            assert allowance.size <= size
        if result.rows:
            received.extend(result.rows)
            break
        assert result.partial
    assert [row.message_id for row in received] == [rows[-1]["message_id"]]


def message_scan_budget(budget):
    from agent_py_agent.agent.conversation.message_cursor_slice import MessageReadAllowance

    return MessageReadAllowance(budget)


@pytest.mark.parametrize('mutation', ['in_place', 'replace'])
def test_frontier_discards_partial_proof_after_source_mutation(tmp_path, monkeypatch, stable_files, mutation):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch)
    rows = [json.loads(line) for line in original.splitlines()]
    identifier = rows[-2]["message_id"]
    allowance = _budget(8192)
    first = store.messages.after_slice_report(
        thread.thread_id, after_message_id=identifier, limit=1, budget=message_scan_budget(allowance))
    assert first.partial and not first.rows and not first.load_errors and allowance.size == allowance.max_bytes
    before = path.read_bytes()
    changed = before.replace(b"cold-segment-body", b"cold-segment-bodY", 1)
    assert changed != before and changed[8192:] == before[8192:]
    if mutation == "in_place":
        with path.open("r+b") as handle:
            handle.write(changed)
        now = path.stat().st_mtime_ns
        os.utime(path, ns=(now, now - 100))
    else:
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(changed)
        replacement.replace(path)
    for _ in range(12):
        result = store.messages.after_slice_report(
            thread.thread_id, after_message_id=identifier, limit=1, budget=message_scan_budget(_budget(8192)))
        assert not result.rows
        if result.load_errors:
            assert result.load_errors[0]["error_type"] == "DataCorruptionError"
            break
    else:
        pytest.fail("changed byte in already verified prefix was not rejected")


def test_dated_curator_validates_large_hot_endpoint_and_keeps_message_limit(tmp_path, monkeypatch, stable_files):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch)
    rows = [json.loads(line) for line in original.splitlines()]
    extra = [store.messages.append({
        "thread_id": thread.thread_id, "role": "assistant", "content": "x" * 4000,
    }) for _ in range(12)]
    assert path.stat().st_size > 20_000
    scan_state, statuses, read_states = {}, [], []
    after_slice = store.messages.after_slice_report

    def observed_read(*args, **kwargs):
        result = after_slice(*args, **kwargs)
        progress = result.continuation
        read_states.append((kwargs.get("locate_only", False), result.reason, result.located,
                            progress.phase if progress else None, progress.offset if progress else None))
        return result

    monkeypatch.setattr(store.messages, "after_slice_report", observed_read)
    for _ in range(16):
        selected, errors = _collect_messages(
            source=CuratorMessageSource(store), cursors={thread.thread_id: rows[-2]["message_id"]},
            limit=10, max_chars=30_000, budget=_budget(20_000),
            thread_bounds={thread.thread_id: extra[-2].message_id}, scan_state=scan_state)
        assert not errors
        statuses.append(scan_state["partial"])
        if selected:
            assert selected[0].message_id == rows[-1]["message_id"]
            assert all(row.message_id != extra[-1].message_id for row in selected)
            break
    else:
        pytest.fail(f"dated curator input stalled at the hot endpoint or rotation frontier: {read_states}")
    assert any(statuses[:-1])


def test_tail_marker_reports_structured_snapshot_change(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    thread = store.threads.get_or_create({"canonical_user_id": "w5-owner"})
    store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": "original"})
    observe = store_messages.file_identity_snapshot

    def sample_changed(path):
        info, change = observe(path)
        return info, change + 1

    monkeypatch.setattr(store_messages, "file_identity_snapshot", sample_changed)
    marker, errors = store.messages.tail_marker_report(thread.thread_id)
    assert not marker
    detail = errors[0]["corruption"]
    assert (detail["record_family"], detail["invariant"], detail["record_key"]) == (
        "conversation.messages", "stable_source_during_tail_observation", f"thread:{thread.thread_id}")
    assert str(tmp_path) not in detail["record_key"] and "original" not in str(detail)


@pytest.mark.parametrize("point", ["snapshot_open", "message_lookup"])
def test_message_lookup_reports_layout_change_with_opaque_record(tmp_path, monkeypatch, point):
    store = ConversationStore(tmp_path)
    thread = store.threads.get_or_create({"canonical_user_id": "w5-owner"})
    entry = store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": "private"})
    if point == "snapshot_open":
        identity = message_scan._hot_transcript_identity

        def different_inode(*args):
            dev, ino = identity(*args)
            return dev, ino + 1

        monkeypatch.setattr(message_scan, "_hot_transcript_identity", different_inode)
    else:
        monkeypatch.setattr(store_messages, "_reader_layout_is_current", lambda reader: False)

    row, errors = store.messages.by_id_report(thread.thread_id, entry.message_id)
    assert row is None
    detail = errors[0]["corruption"]
    assert detail["record_family"] == "conversation.messages"
    assert detail["invariant"] == f"stable_layout_during_{point}"
    assert detail["record_key"] == f"thread:{thread.thread_id}"
    assert str(tmp_path) not in str(detail) and "private" not in str(detail)
