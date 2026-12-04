"""事件段复制的行为回归。真实扩容与升级验收独立执行。"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.history.event_segments import EventSegmentTier
from agent_py_agent.agent.local_storage import events as events_module
from agent_py_agent.agent.local_storage.events import event_maintenance_slice, event_segments_dir
from agent_py_agent.agent.memory_store.owner_resources import build_owner_local_store
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget


@pytest.fixture
def sealed_events(tmp_path):
    owner = tmp_path / "owners" / "local" / "main"
    events = owner / "data" / "store" / "events.jsonl"
    segments = event_segments_dir(events)
    segments.mkdir(parents=True, mode=0o700)
    target = tmp_path / "staged-owner"
    target.mkdir(mode=0o700)
    segment = segments / "2026-10-01.2.jsonl"
    # 保留超长行的跨页偏移与坏字节，禁止以重新编码的 JSON 代替原字节。
    contents = b'{"payload":"' + b"x" * 180_000 + b'"}\n\xff\x00last line without newline'
    segment.write_bytes(contents)
    os.chmod(segment, 0o600)
    return owner, events, target, segment, contents


def test_copies_and_restores_exact_bytes_across_resumed_pages(sealed_events):
    owner, events, target, segment, contents = sealed_events
    tier = EventSegmentTier(target, period="week", max_segment_bytes=32_768)
    source = tier.pin(owner, events, segment.name)

    too_small = tier.copy_page(owner, source, budget=StorageLaneBudget(1, 32_767, None))
    assert (too_small.status, too_small.next_offset, too_small.copied_bytes) == ("budget_exhausted", 0, 0)
    assert not (target / "data").exists()

    budget = StorageLaneBudget(1, 32_768, None)
    progress = tier.copy_page(owner, source, budget=budget)
    assert progress.next_offset == 32_768
    assert tier.read_page(source, 13).payload == contents[13:32_768]
    assert tier.read_page(source, 32_768).status == "missing"

    # 重建适配器，同一 owner 下按持久续点继续，原封存文件仍可供旧程序打开。
    tier = EventSegmentTier(target, period="week", max_segment_bytes=32_768)
    for _ in range(10):
        progress = tier.copy_page(owner, source, budget=budget)
        if progress.status == "copied":
            break
    assert progress.status == "copied"
    assert progress.next_offset == len(contents)
    assert segment.read_bytes() == contents
    restored = b"".join(
        tier.read_page(source, offset).payload for offset in range(0, len(contents), source.page_bytes)
    )
    assert restored == contents
    assert tier.copy_page(owner, source, budget=budget).copied_bytes == 0


def test_changed_source_cannot_extend_old_cursor(sealed_events):
    owner, events, target, segment, contents = sealed_events
    tier = EventSegmentTier(target, period="day", max_segment_bytes=0)
    source = tier.pin(owner, events, segment.name)
    budget = StorageLaneBudget(1, source.page_bytes, None)
    first = tier.copy_page(owner, source, budget=budget)
    with segment.open("ab") as handle:
        handle.write(b"updated")

    retry = tier.copy_page(owner, source, budget=budget)
    assert (retry.status, retry.next_offset, retry.copied_bytes) == ("source_changed", first.next_offset, 0)
    assert tier.read_page(source, 0).payload == contents[:source.page_bytes]
    assert tier.read_page(source, first.next_offset).status == "missing"


def test_registered_missing_page_does_not_resurrect_original(sealed_events):
    owner, events, target, segment, contents = sealed_events
    tier = EventSegmentTier(target, period="day", max_segment_bytes=0)
    source = tier.pin(owner, events, segment.name)
    budget = StorageLaneBudget(1, source.page_bytes, None)
    tier.copy_page(owner, source, budget=budget)
    cold_file, = (target / "data" / "cold_segments").glob("local_events/segments/*/*/*.bin")
    cold_file.unlink()
    assert segment.read_bytes() == contents
    assert tier.read_page(source, 0).status == "partial"


def test_missing_locator_with_committed_cursor_is_partial(sealed_events):
    owner, events, target, segment, _ = sealed_events
    tier = EventSegmentTier(target, period="day", max_segment_bytes=0)
    source = tier.pin(owner, events, segment.name)
    tier.copy_page(owner, source, budget=StorageLaneBudget(1, source.page_bytes, None))
    index = target / "data" / "cold_segments" / "local_events" / "index.sqlite3"
    with closing(sqlite3.connect(index)) as conn, conn:
        conn.execute("DELETE FROM locations WHERE generation = ?", (source.generation,))
    missing = tier.read_page(source, 0)
    assert (missing.status, missing.code) == ("partial", "EVENT_SEGMENT_REGISTERED_PAGE_MISSING")


def test_active_path_and_overlap_are_excluded(sealed_events):
    owner, events, _, segment, _ = sealed_events
    tier = EventSegmentTier(owner, period="day", max_segment_bytes=0)
    with pytest.raises(ValueError, match="EVENT_SEGMENT_NAME_INVALID"):
        tier.pin(owner, events, events.name)
    source = tier.pin(owner, events, segment.name)
    with pytest.raises(ValueError, match="EVENT_SEGMENT_TARGET_OVERLAP"):
        tier.copy_page(owner, source, budget=StorageLaneBudget(1, source.page_bytes, None))


def _open_owner_store(owner, *, period, cap):
    return build_owner_local_store(
        SimpleNamespace(cold_segment_period=period, cold_segment_max_bytes=cap),
        {
            "local_store_path": owner / "local.db",
            "local_store_files_dir": owner / "files",
            "local_store_events_path": owner / "events.jsonl",
        },
    )


@pytest.mark.parametrize("scope", ["local/main", "feishu/scoped-owner"])
def test_owner_writer_rotates_at_configured_byte_limit(tmp_path, scope):
    store = _open_owner_store(tmp_path / scope, period="day", cap=1)
    event = store.record_event("first")
    pinned = store.events_path.read_bytes()
    store.record_event("second")
    sealed, = event_segments_dir(store.events_path).glob("*.jsonl")
    assert sealed.read_bytes() == pinned
    assert json.loads(pinned)["event_id"] == event.event_id


def test_week_boundary_preserves_original_terminal_date(tmp_path, monkeypatch):
    store = _open_owner_store(tmp_path / "local/main", period="week", cap=0)
    week_peak = datetime.fromisoformat("2026-11-18T12:00:00+00:00").timestamp()
    next_week = datetime.fromisoformat("2026-11-23T12:00:00+00:00").timestamp()
    monkeypatch.setattr(events_module.time, "time", lambda: week_peak)
    first = b'{"event_id":"first","created_at":"2026-11-17T18:30:00Z"}\n'
    payload = b'{"event_id":"second","created_at":"2026-11-17T19:30:00Z","payload":"' + (
        b"x" * events_module.STORAGE_LANE_SLICE_BYTES
    ) + b'"}\n'
    store.events_path.write_bytes(first + payload)

    same_week_event = store.record_event("same_week")
    assert not event_segments_dir(store.events_path).exists()
    prior = store.events_path.read_bytes()

    monkeypatch.setattr(events_module.time, "time", lambda: next_week)
    store.record_event("next_week")
    sealed = event_segments_dir(store.events_path) / "2026-11-18.jsonl"
    assert sealed.read_bytes() == prior
    assert json.loads(prior.splitlines()[-1])["event_id"] == same_week_event.event_id

@pytest.mark.parametrize("identity", [
    OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "scoped-owner"),
])
def test_due_event_slice_defers_legacy_segment_and_resumes_same_owner(tmp_path, identity):
    base = ensure_my_agent_home(tmp_path)
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    policy = Path(home.owner_retention_json)
    policy.write_text(json.dumps(MemoryRetentionPolicy(audit_days=90).to_dict()), encoding="utf-8")
    segments = home.owner_home_dir / "workspace/runtime/workspaces/legacy/local_store/events-daily"
    segments.mkdir(parents=True)
    segment = segments / "2020-01-01.jsonl"
    contents = b'{"event_id":"old","created_at":"2020-01-01T00:00:00Z"}\n'
    segment.write_bytes(contents)

    now = time.time()
    with event_maintenance_slice(time.monotonic() - 1):
        paused = owner_maintenance._maintain_local_store_events(home, now=now)
    assert paused["partial"] and paused["reason"] == "budget_exhausted"
    assert paused["cursor"]["pending"] == ["workspace/runtime/workspaces/legacy/local_store/local.db"]
    assert segment.read_bytes() == contents

    with event_maintenance_slice(time.monotonic() + 10):
        resumed = owner_maintenance._maintain_local_store_events(home, now=now, cursor=paused["cursor"])
    assert resumed["deleted_jsonl"] == 1 and not resumed["partial"]
    assert not segment.exists()


def test_event_sqlite_writer_busy_pauses_then_releases_for_continuation(tmp_path):
    store = _open_owner_store(tmp_path / "local/main", period="day", cap=0)
    store.record_event("before")
    now = time.time() + 60
    with closing(sqlite3.connect(store.db_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with event_maintenance_slice(time.monotonic() + 10):
            paused = owner_maintenance._maintain_event_store(store.root, now=now, age_before=now)
        assert paused["partial"] and "busy" in (paused.get("reason") or paused["deferred_reason"])
        assert writer.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
        writer.rollback()

    with event_maintenance_slice(time.monotonic() + 10):
        resumed = owner_maintenance._maintain_event_store(store.root, now=now, age_before=now)
    assert resumed["deleted_db"] == 1 and not resumed["partial"]
