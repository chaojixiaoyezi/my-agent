"""通过规范消息写口、冷转、Curator 读片及公开诊断复现 W5 回归。"""
from __future__ import annotations

import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event, local
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import (
    ConversationStore,
    message_cursor,
    message_cursor_slice,
    message_scan,
    store_messages,
)
from agent_py_agent.agent.io.cursor_cache import CursorCache
from agent_py_agent.agent.memory_store.curator_inputs import CuratorMessageSource, _collect_messages
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_rework_r9_conversation_transcript_retention import (
    _owner,
    _rotated_conversation,
)


def _budget(size):
    return RetentionScanBudget(32, size, time.monotonic() + 30)


@pytest.fixture
def stable_files(monkeypatch):
    # 快进各读取路径共用的可信时钟，仍按真实 FD、inode、mtime 和 ChangeTime 核对每片。
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(
        time=lambda: time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS + 1))
    monkeypatch.setattr(message_cursor, "_MESSAGE_CURSORS", CursorCache(message_cursor._MESSAGE_CURSOR_CACHE_MAX_COUNT))
    monkeypatch.setattr(message_scan, "_TRANSCRIPT_FRONTIERS", CursorCache(message_scan._TRANSCRIPT_FRONTIERS.limit))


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


def test_interleaved_append_once_keeps_bounded_io_through_eviction(tmp_path, monkeypatch, stable_files):
    store = ConversationStore(tmp_path)
    thread = store.threads.create(canonical_user_id="owner")
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "x" * 8192}
    first = store.messages.append_once(request, dedupe_key="first")
    for i in range(96):
        store.messages.append_once(request, dedupe_key=f"seed-{i}")
    path = store.storage.message_path(thread.thread_id)
    assert 800_000 < path.stat().st_size < 850_000
    peers = []
    for i in range(64):
        peer = store.threads.create(canonical_user_id=f"peer-{i}")
        small = {"thread_id": peer.thread_id, "role": "assistant", "content": "peer"}
        peers.append((small, store.messages.append_once(small, dedupe_key="peer")))
    reads = _count_reads(path, monkeypatch)
    for i in range(6):
        for small, original in peers:
            assert store.messages.append_once(small, dedupe_key="peer").message_id == original.message_id
        assert str(path) not in message_scan._DEDUPE_INDEX_CACHE
        reads.clear()
        assert store.messages.append_once(request, dedupe_key="first") == first
        assert sum(size for _, size in reads) < 10_000
        reads.clear()
        size = path.stat().st_size
        added = store.messages.append_once(request, dedupe_key=f"new-{i}")
        assert sum(size for _, size in reads) < 10_000 and path.stat().st_size > size
        assert store.messages.append_once(request, dedupe_key=f"new-{i}") == added
    assert path.read_bytes().count(b"\n") == 103


def test_durable_dedupe_rebuilds_after_restoring_older_index(tmp_path, monkeypatch, stable_files):
    store = ConversationStore(tmp_path)
    thread = store.threads.create(canonical_user_id="restore")
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "old"}
    first = store.messages.append_once(request, dedupe_key="first")
    path = store.storage.message_path(thread.thread_id)
    index = path.with_name("." + path.name + ".dedupe.sqlite3")
    backup = index.read_bytes()
    second = store.messages.append_once({**request, "content": "committed"}, dedupe_key="second")
    stale = index.with_suffix(".restored")
    stale.write_bytes(backup)
    stale.replace(index)
    with message_scan._DEDUPE_INDEX_LOCK:
        message_scan._DEDUPE_INDEX_CACHE.pop(str(path), None)
    assert store.messages.append_once({**request, "content": "committed"}, dedupe_key="second") == second
    assert store.messages.append_once(request, dedupe_key="first") == first
    assert len(path.read_bytes().splitlines()) == 2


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


def _pause_prepared_writers(monkeypatch, count, *, timeout=15):
    ready, release, worker = Barrier(count + 1), Event(), local()
    prepare = store_messages.prepare_message_dedupe

    def pause(path, key):
        observed = prepare(path, key)
        if not getattr(worker, "prepared", False):
            worker.prepared = True
            ready.wait(timeout=timeout)
            assert release.wait(timeout)
        return observed

    monkeypatch.setattr(store_messages, "prepare_message_dedupe", pause)
    return ready, release


def test_synchronized_distinct_dedupe_keys_commit_every_message(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    thread = store.threads.create(canonical_user_id="distinct-writers")
    path = store.storage.message_path(thread.thread_id)
    entries = []
    for start in range(0, 36, 12):
        with monkeypatch.context() as patch:
            ready, release = _pause_prepared_writers(patch, 12)
            with ThreadPoolExecutor(max_workers=12) as pool:
                pending = [
                    pool.submit(store.messages.append_once,
                                {"thread_id": thread.thread_id, "role": "assistant", "content": str(number)},
                                dedupe_key=f"key-{number}")
                    for number in range(start, start + 12)
                ]
                try:
                    ready.wait(timeout=15)
                finally:
                    release.set()
                entries.extend(result.result(timeout=15) for result in pending)
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert len(rows) == len({row["message_id"] for row in rows}) == 36
    assert {row["metadata"]["dedupe_key"]: row["content"] for row in rows} == {
        f"key-{number}": str(number) for number in range(36)}
    assert {row["message_id"] for row in rows} == {entry.message_id for entry in entries}


def test_concurrent_retries_hold_original_commit_across_cache_eviction(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    thread = store.threads.get_or_create({"canonical_user_id": "w5-owner"})
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "only one"}
    with monkeypatch.context() as patch:
        ready, release = _pause_prepared_writers(patch, 12)
        with ThreadPoolExecutor(max_workers=12) as pool:
            pending = [pool.submit(store.messages.append_once, request, dedupe_key="one") for _ in range(12)]
            try:
                ready.wait(timeout=15)
            finally:
                release.set()
            entries = tuple(result.result(timeout=15) for result in pending)
    assert len({entry.message_id for entry in entries}) == 1
    path = store.storage.message_path(thread.thread_id)
    with message_scan._DEDUPE_INDEX_LOCK:
        message_scan._DEDUPE_INDEX_CACHE.pop(str(path))
    assert store.messages.append_once(request, dedupe_key="one") == entries[0]
    assert path.read_bytes().count(b"\n") == 1


@pytest.mark.parametrize("mutation", ["rewrite", "truncate", "replace"])
def test_dedupe_discards_prepared_key_after_unregistered_mutation(tmp_path, monkeypatch, mutation):
    store = ConversationStore(tmp_path)
    thread = store.threads.create(canonical_user_id="stale-key")
    path = store.storage.message_path(thread.thread_id)
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "original"}
    old = store.messages.append_once(request, dedupe_key="key")
    ready, release = _pause_prepared_writers(monkeypatch, 1)
    updated = {**request, "content": "new value", "metadata": {"dedupe_key": "key"}}
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(store.messages.append_once, updated, dedupe_key="key")
        try:
            ready.wait(timeout=15)
            stamp = path.stat()
            raw = path.read_bytes().replace(b'"dedupe_key": "key"', b'"dedupe_key": "old"')
            if mutation == "rewrite":
                path.write_bytes(raw)
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            elif mutation == "truncate":
                path.write_bytes(b"")
            else:
                replacement = path.with_suffix(".replacement")
                replacement.write_bytes(raw)
                replacement.replace(path)
            canonical = store.messages.append(updated)
        finally:
            release.set()
        assert pending.result(timeout=15) == canonical
    assert canonical.message_id != old.message_id
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert [row["message_id"] for row in rows if row["metadata"]["dedupe_key"] == "key"] == [canonical.message_id]


def test_dedupe_prepares_again_after_rotation_changes_layout(tmp_path, monkeypatch):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch, fault="replace")
    first = json.loads(original.splitlines()[0])
    request = {"thread_id": thread.thread_id, "role": first["role"], "content": first["content"]}
    stamp = path.stat()
    ready, release = _pause_prepared_writers(monkeypatch, 1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(store.messages.append_once, request, dedupe_key="retention-0")
        try:
            ready.wait(timeout=15)
            rotation = message_scan.rotate_committed_transcript(
                store.storage, thread, compact_root=home.owner_compact_dir)
            assert rotation["rotated_rows"] > 0 and path.stat().st_ino != stamp.st_ino
        finally:
            release.set()
        assert pending.result(timeout=15).message_id == first["message_id"]
    with message_scan.TranscriptReader(path) as reader:
        assert reader.read() == original


def test_dedupe_retries_when_cold_prefix_generation_changes(tmp_path, monkeypatch):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch)
    cold_row = json.loads(original.splitlines()[0])
    request = {"thread_id": thread.thread_id, "role": cold_row["role"], "content": cold_row["content"]}
    ready, resume = Event(), Event()
    attempts = []
    original_open = Path.open
    prepare = store_messages.prepare_message_dedupe

    class PausedRead:
        def __init__(self, handle):
            self.handle = handle

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size):
            block = self.handle.read(size)
            if size >= 4096 and not ready.is_set():
                ready.set()
                assert resume.wait(15)
            return block

    def open_hot(target, *args, **kwargs):
        handle = original_open(target, *args, **kwargs)
        return PausedRead(handle) if target == path and args == ("rb",) and not ready.is_set() else handle

    def track_prepare(*args):
        observed = prepare(*args)
        attempts.append(observed)
        return observed

    monkeypatch.setattr(message_scan, "_TRANSCRIPT_FRONTIERS", CursorCache(message_scan._TRANSCRIPT_FRONTIERS.limit))
    monkeypatch.setattr(Path, "open", open_hot)
    monkeypatch.setattr(store_messages, "prepare_message_dedupe", track_prepare)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(store.messages.append_once, request, dedupe_key="retention-0")
        try:
            assert ready.wait(15), "cold lookup did not start verifying the original prefix"
            concurrent = store.messages.append({**request, "content": "concurrent"})
        finally:
            resume.set()
        assert pending.result(timeout=15).message_id == cold_row["message_id"]
    assert len(attempts) == 2 and attempts[0] is None and attempts[1] is not None
    assert json.loads(path.read_bytes().splitlines()[-1])["message_id"] == concurrent.message_id


def test_dedupe_fails_on_corrupted_cold_segment_without_retry(tmp_path, monkeypatch):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch)
    segment = path.parent / "archive" / thread.thread_id / "seg-00000000000000000001.jsonl"
    with segment.open("r+b") as handle:
        handle.write(b"!")
    cold_row = json.loads(original.splitlines()[0])
    request = {"thread_id": thread.thread_id, "role": cold_row["role"], "content": cold_row["content"]}
    hot = path.read_bytes()
    attempts = []
    prepare = store_messages.prepare_message_dedupe

    def track_prepare(*args):
        attempts.append(args)
        return prepare(*args)

    monkeypatch.setattr(store_messages, "prepare_message_dedupe", track_prepare)
    with pytest.raises(DataCorruptionError, match="canonical transcript segment digest or length mismatches"):
        store.messages.append_once(request, dedupe_key="retention-0")
    assert len(attempts) == 1
    assert path.read_bytes() == hot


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


def test_frontier_resumes_only_after_fresh_hot_source_settles(tmp_path, monkeypatch):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch, fault="final_write")
    target, expected = [json.loads(line) for line in original.splitlines()[-2:]]
    hot = path.read_bytes()
    assert hot != original and json.loads(hot.splitlines()[-1]) == expected
    source = message_scan._optional_hot_source(path)
    assert source is not None and source[-1] is not None
    changed_at = max(source[3], source[4], source[-1]) / 1_000_000_000
    now = changed_at + 1.999
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: now))

    def read():
        return store.messages.after_slice_report(
            thread.thread_id, after_message_id=target["message_id"], limit=1,
            budget=message_scan_budget(_budget(20_000)))

    assert not message_scan._settled_hot_source(source)
    for _ in range(3):
        young = read()
        assert young.partial and not young.rows and not young.load_errors
        assert message_scan._optional_hot_source(path) == source

    now = changed_at + 2.001
    assert message_scan._settled_hot_source(source)
    # 前缀核验和末条读取仍各用原 20,000 字节片，可信后可以在同一源上续做。
    for _ in range(3):
        recovered = read()
        assert not recovered.load_errors
        if recovered.rows:
            break
        assert recovered.partial
    else:
        pytest.fail("跨过可信窗口后，真实冷转布局未在三个读片内恢复末条")
    assert not recovered.partial
    assert [(row.message_id, row.content) for row in recovered.rows] == [
        (expected["message_id"], expected["content"]),
    ]
    assert message_scan._optional_hot_source(path) == source and path.read_bytes() == hot


@pytest.mark.parametrize("legacy", [False, True])
def test_factory_frontier_makes_progress_with_256_competing_threads(tmp_path, monkeypatch, stable_files, legacy):
    from agent_py_agent.tests import test_rework_r9_conversation_transcript_retention as rotation

    class RowBodies:
        def __radd__(self, prefix):
            return prefix + "x" * {"row-0:": 1_200_000, "row-1:": 9_531_720, "row-2:": 12}[prefix]

    monkeypatch.setattr(rotation, "ROWS", 3)
    monkeypatch.setattr(rotation, "ROW_BODY", RowBodies())
    home, _ = _owner(tmp_path)
    store, thread, path, _ = _rotated_conversation(home, monkeypatch)
    hot = path.read_bytes().splitlines(keepends=True)
    target, expected = (json.loads(raw)["message_id"] for raw in hot[-2:])
    manifest_path = path.with_suffix(".manifest.json")
    state = json.loads(manifest_path.read_bytes())
    assert 9_500_000 < state["hot_frontier"]["bytes"] < 10_000_000
    # 旧读取器按这三个字段逐字比较，升级不能改变其完整 SHA 或清单身份。
    assert state["hot_frontier"] == {"bytes": sum(map(len, hot)), "lines": len(hot),
                                     "sha256": hashlib.sha256(b"".join(hot)).hexdigest()}
    if legacy:
        del state["frontier_chunks_v1"]
        manifest_path.write_text(json.dumps(state))
    peers = []
    for i in range(256):
        peer = store.threads.create(canonical_user_id=f"peer-{i}")
        entry = store.messages.append({"thread_id": peer.thread_id, "role": "user", "content": "peer"})
        small = store.storage.message_path(peer.thread_id)
        raw = small.read_bytes()
        proof = {"bytes": len(raw), "lines": 1, "sha256": hashlib.sha256(raw).hexdigest()}
        peers.append((small, entry, proof))

    checkpoint_restarted = False
    scanned_bytes = 0
    for attempt in range(20):
        budget = RetentionScanBudget.default()
        result = store.messages.after_slice_report(thread.thread_id, after_message_id=target, limit=1,
                                                  budget=message_scan_budget(budget))
        scanned_bytes += budget.size
        assert not result.load_errors
        if result.rows:
            assert [message.message_id for message in result.rows] == [expected]
            assert attempt > 0
            assert legacy or checkpoint_restarted
            break
        assert result.partial
        if not legacy and not checkpoint_restarted:
            # 真实时间片可能先让步，等原派生库发表实际水位再清除进程状态。
            from agent_py_agent.agent.conversation.transcript_position_index import (
                resolve_transcript_owner_dedupe,
            )
            from agent_py_agent.agent.user_space import kept_files

            owner_root, tkey = resolve_transcript_owner_dedupe(path)
            with kept_files._borrow_read_connection(owner_root, "user") as db:
                frontier = db.execute(
                    "SELECT offset_bytes FROM message_dedupe_state WHERE transcript_key=? AND kind='frontier:0'",
                    (tkey,),
                ).fetchone()
            if frontier is not None:
                offset, = frontier
                assert 0 < offset <= scanned_bytes
                monkeypatch.setattr(message_cursor_slice, "_pending_reads", message_scan._PendingReads())
                store = ConversationStore(store.storage.root)
                checkpoint_restarted = True
        for small, entry, proof in peers:
            with small.open("rb") as handle:
                assert message_scan._transcript_prefix_matches(
                    handle, {"rotation_id": small.stem, "hot_frontier": proof}, path=small)
            # 这些短读取只用于驱逐缓存。被测大转录仍使用真实默认时间片。
            peer_budget = _budget(budget.max_bytes)
            page = store.messages.after_slice_report(entry.thread_id, limit=1, budget=message_scan_budget(peer_budget))
            assert [row.message_id for row in page.rows] == [entry.message_id], page

        assert all(key[0] != str(path) for key in message_scan._TRANSCRIPT_FRONTIERS._items)
    else:
        pytest.fail("跨 256 个会话的公平轮转一直未返回原消费 ID 之后的消息")


def test_damaged_frontier_checkpoint_rechecks_original_sha_before_reporting_corruption(tmp_path, monkeypatch, stable_files):
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch)
    rows = [json.loads(line) for line in original.splitlines()]
    def read():
        return store.messages.after_slice_report(thread.thread_id, after_message_id=rows[-2]["message_id"], limit=1,
                                                 budget=message_scan_budget(_budget(8192)))
    assert read().partial
    from agent_py_agent.agent.conversation.transcript_position_index import (
        resolve_transcript_owner_dedupe,
    )
    from agent_py_agent.agent.user_space import kept_files

    owner_root, tkey = resolve_transcript_owner_dedupe(path)
    with kept_files.transaction(owner_root, scope="user", durable=False) as db:
        assert db.execute(
            "UPDATE message_dedupe_state SET chain=zeroblob(32) WHERE transcript_key=? AND kind='frontier:0'",
            (tkey,),
        ).rowcount == 1
    monkeypatch.setattr(message_scan, "_TRANSCRIPT_FRONTIERS", CursorCache(message_scan._TRANSCRIPT_FRONTIERS.limit))
    monkeypatch.setattr(message_cursor_slice, "_pending_reads", message_scan._PendingReads())
    for _ in range(2 * path.stat().st_size // 8192 + 30):
        result = read()
        assert not result.load_errors
        if result.rows:
            assert result.rows[0].message_id == rows[-1]["message_id"]
            break
        assert result.partial
    else:
        pytest.fail("损坏的派生水位阻止了对原始 SHA-256 的复核")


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


def _append_from_process(root, thread_id, pipe, announce_ready=False):
    store = ConversationStore(root)
    with pipe:
        if announce_ready:
            pipe.send(True)
        while request := pipe.recv():
            row = store.messages.append({"thread_id": thread_id, "role": "assistant", "content": "concurrent",
                                         **(request if isinstance(request, dict) else {})})
            pipe.send(row.message_id)


def test_dedupe_reconciles_canonical_cross_process_writes(tmp_path, monkeypatch):
    from multiprocessing import get_context

    store = ConversationStore(tmp_path)
    thread = store.threads.create(canonical_user_id="cross-process-dedupe")
    path = store.storage.message_path(thread.thread_id)
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "concurrent"}
    seed = store.messages.append({**request, "content": "prefix"})
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    writer = ctx.Process(target=_append_from_process, args=(store.storage.root, thread.thread_id, child, True))
    writer.start()
    child.close()
    attempts = 0
    prepare = store_messages.prepare_message_dedupe

    def track_prepare(*args):
        nonlocal attempts
        attempts += 1
        return prepare(*args)

    monkeypatch.setattr(store_messages, "prepare_message_dedupe", track_prepare)
    ready, release = _pause_prepared_writers(monkeypatch, 1, timeout=60)
    try:
        assert parent.poll(60) and parent.recv() is True
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(store.messages.append_once, request, dedupe_key="cross-process")
            try:
                ready.wait(timeout=15)
                parent.send(True)
                assert parent.poll(30)
                unrelated = parent.recv()
                parent.send({"metadata": {"dedupe_key": "cross-process"}})
                assert parent.poll(30)
                committed = parent.recv()
            finally:
                release.set()
            assert pending.result(timeout=15).message_id == committed
    finally:
        if writer.is_alive():
            parent.send(False)
        parent.close()
        writer.join(10)
        if writer.is_alive():
            writer.terminate()
            writer.join(10)
    assert writer.exitcode == 0 and attempts == 1
    assert [json.loads(line)["message_id"] for line in path.read_bytes().splitlines()] == [
        seed.message_id, unrelated, committed]


def test_cross_process_append_preserves_frontier_and_locate_progress(tmp_path, monkeypatch):
    from multiprocessing import get_context

    from agent_py_agent.tests import test_rework_r9_conversation_transcript_retention as rotation

    class RowBodies:
        def __radd__(self, prefix):
            return prefix + "x" * {"row-0:": 1_200_000, "row-1:": 10_651_200, "row-2:": 12}[prefix]

    monkeypatch.setattr(rotation, "ROWS", 3)
    monkeypatch.setattr(rotation, "ROW_BODY", RowBodies())
    home, _ = _owner(tmp_path)
    store, thread, path, original = _rotated_conversation(home, monkeypatch)
    target = json.loads(original.splitlines()[-1])["message_id"]
    expected = store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": "next"})
    manifest = path.with_suffix(".manifest.json").read_bytes()
    frontier = json.loads(manifest)["hot_frontier"]
    assert 10_650_000 < frontier["bytes"] < 10_660_000
    before = path.stat()
    monkeypatch.setattr(message_scan, "_TRANSCRIPT_FRONTIERS", CursorCache(message_scan._TRANSCRIPT_FRONTIERS.limit))
    monkeypatch.setattr(message_cursor_slice, "_pending_reads", message_scan._PendingReads())
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    writer = ctx.Process(target=_append_from_process, args=(store.storage.root, thread.thread_id, child, True))
    writer.start()
    child.close()
    entries = []

    def append():
        parent.send(True)
        assert parent.poll(30), "canonical writer did not complete while reader's slice was in flight"
        entries.append(parent.recv())

    class InterleavedBudget(RetentionScanBudget):
        appended = False

        def charge(self, *, entries=0, size=0):
            super().charge(entries=entries, size=size)
            if size >= 65536 and not self.appended:
                self.appended = True
                append()

    progress, offsets = [], []
    try:
        # 子进程启动与初始化完成后才开始给每次追加计时。
        assert parent.poll(60) and parent.recv() is True, "canonical writer process did not become ready"
        for _ in range(36):
            append()
            result = store.messages.after_slice_report(
                thread.thread_id, after_message_id=target, limit=1, budget=message_scan_budget(
                    InterleavedBudget(32, 512 * 1024, time.monotonic() + 30)))
            assert not result.load_errors, result.load_errors
            from agent_py_agent.agent.conversation.transcript_position_index import (
                resolve_transcript_owner_dedupe,
            )
            from agent_py_agent.agent.user_space import kept_files

            owner_root, tkey = resolve_transcript_owner_dedupe(path)
            with kept_files._borrow_read_connection(owner_root, "user") as db:
                offset = db.execute(
                    "SELECT offset_bytes FROM message_dedupe_state WHERE transcript_key=? AND kind='frontier:0'",
                    (tkey,),
                ).fetchone()
                if offset:
                    progress.append(offset[0])
            if result.continuation and result.continuation.phase == 'locate':
                offsets.append(result.continuation.offset)
            if result.rows:
                assert [row.message_id for row in result.rows] == [expected.message_id]
                break
            assert result.partial
        else:
            pytest.fail("concurrent canonical appends prevented the next retained message from being returned")
        assert progress == sorted(progress) and len(set(progress)) > 10
        assert offsets == sorted(offsets) and any(offset > 512 * 1024 for offset in offsets)
        assert len(entries) > 24
        assert path.stat().st_ino == before.st_ino and path.stat().st_size > before.st_size
        assert path.with_suffix(".manifest.json").read_bytes() == manifest
        with path.open("rb") as raw:
            assert hashlib.sha256(raw.read(frontier["bytes"])).hexdigest() == frontier["sha256"]
    finally:
        if writer.is_alive():
            parent.send(False)
        parent.close()
        writer.join(10)
        if writer.is_alive():
            writer.terminate()
            writer.join(10)
    assert writer.exitcode == 0


def test_dedupe_rebuild_pages_release_message_lock_and_sqlite_writer(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from agent_py_agent.agent.conversation.transcript_position_index import transcript_derived_paths

    store = ConversationStore(tmp_path)
    thread = store.threads.create(canonical_user_id="dedupe-rebuild")
    path = store.storage.message_path(thread.thread_id)
    row = store.messages.append_once(
        {"thread_id": thread.thread_id, "role": "assistant", "content": "old"}, dedupe_key="first")
    template = row.to_dict()
    # 模拟升级时已存在的旧规范 JSONL，覆盖原 16384 键范围。
    with path.open("ab") as handle:
        for n in range(16_400):
            handle.write((json.dumps({**template, "message_id": f"legacy-{n}",
                                      "metadata": {"dedupe_key": f"key-{n}"}}) + "\n").encode())
    database = transcript_derived_paths(path)[1]
    database.unlink()
    reached, advance = Event(), Event()
    page_sizes, held_connections = [], local()
    original_page, original_db = message_scan._dedupe_address_page, message_scan._hot_dedupe_db

    @contextmanager
    def watched_database(*args, **kwargs):
        with original_db(*args, **kwargs) as db:
            held_connections.connection = db
            try:
                yield db
            finally:
                held_connections.connection = None

    def watched_page(handle, end, key):
        assert getattr(held_connections, "connection", None) is None
        with locked_json_path(path, blocking=False):
            assert handle.tell() < end
        result = original_page(handle, end, key)
        page_sizes.append(len(result[0]))
        if not reached.is_set():
            reached.set()
            assert advance.wait(30)
        return result

    monkeypatch.setattr(message_scan, "_hot_dedupe_db", watched_database)
    monkeypatch.setattr(message_scan, "_dedupe_address_page", watched_page)
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "old"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        lookup = pool.submit(store.messages.append_once, request, dedupe_key="first")
        try:
            assert reached.wait(30)
            concurrent = store.messages.append({**request, "content": "writer can advance"})
        finally:
            advance.set()
        assert lookup.result(timeout=60) == row
    assert len(page_sizes) > 64 and max(page_sizes) <= 256
    assert len(path.read_bytes().splitlines()) == 16_402
    # 如果竞争写入打断派生库的原代 CAS，下一次稳定查询完成索引修复。
    assert store.messages.append_once(request, dedupe_key="key-16399").message_id == "legacy-16399"
    with message_scan._hot_dedupe_db(path, read_only=True) as db:
        slot, = db.execute("SELECT slot FROM dedupe_head").fetchone()
        assert db.execute("SELECT count(*) FROM dedupe_rows WHERE slot=?", (slot,)).fetchone() == (16_401,)
    assert store.messages.recent(thread.thread_id, limit=1) == [concurrent]


def test_legacy_dedupe_keeps_verified_prefix_while_projected_rebuild_loses_cas(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.transcript_position_index import transcript_derived_paths

    store = ConversationStore(tmp_path)
    thread = store.threads.create(canonical_user_id="legacy-contention")
    path = store.storage.message_path(thread.thread_id)
    request = {"thread_id": thread.thread_id, "role": "assistant", "content": "legacy"}
    first = store.messages.append_once(request, dedupe_key="first")
    with path.open("ab") as handle:
        for number in range(499):
            row = {**first.to_dict(), "message_id": f"legacy-{number}",
                   "metadata": {"dedupe_key": f"legacy-{number}"}}
            handle.write((json.dumps(row) + "\n").encode())
    transcript_derived_paths(path)[1].unlink()
    added = []
    page = message_scan._dedupe_address_page
    with ThreadPoolExecutor(max_workers=2) as pool:
        def interleave_after_first_page(handle, end, key):
            start = handle.tell()
            result = page(handle, end, key)
            if start == 0:
                added.append(pool.submit(store.messages.append, {**request, "content": "concurrent"}).result(30))
            return result

        monkeypatch.setattr(message_scan, "_dedupe_address_page", interleave_after_first_page)
        lookup = pool.submit(store.messages.append_once, request, dedupe_key="first")
        assert lookup.result(60) == first
    assert 1 <= len(added) <= 2
    ids = [json.loads(line)["message_id"] for line in path.read_bytes().splitlines()]
    assert ids == [first.message_id, *(f"legacy-{number}" for number in range(499)),
                   *(entry.message_id for entry in added)]
