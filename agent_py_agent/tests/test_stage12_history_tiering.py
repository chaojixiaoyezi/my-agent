"""原生事件封存、旧段保留与维护续片回归。"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import events as events_module
from agent_py_agent.agent.local_storage.events import (
    event_maintenance_slice,
    event_segment_manifest_path,
    event_segments_dir,
    iter_event_jsonl_paths,
)
from agent_py_agent.agent.memory_store.owner_resources import build_owner_local_store
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    resolve_storage_lane,
    validate_lane_receipt,
)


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
def test_idle_owner_lane_seals_native_old_active_event_file(tmp_path, monkeypatch, identity):
    base = ensure_my_agent_home(tmp_path)
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    Path(home.owner_retention_json).write_text(
        json.dumps(MemoryRetentionPolicy(audit_days=365).to_dict()), encoding="utf-8",
    )
    config = AgentConfig()
    assert (config.cold_segment_period, config.cold_segment_max_bytes) == ("day", 50 * 1024 * 1024)
    owner_dir = home.owner_data_dir / "local_store"
    store = _open_owner_store(owner_dir, period=config.cold_segment_period, cap=config.cold_segment_max_bytes)
    yesterday = datetime.fromisoformat("2026-12-01T15:30:00+00:00").timestamp()
    with monkeypatch.context() as previous_day:
        previous_day.setattr(events_module, "time", SimpleNamespace(time=lambda: yesterday, monotonic=time.monotonic))
        store.record_event("legacy_first")
        store.record_event("legacy_payload", payload={"details": "x" * (events_module.STORAGE_LANE_SLICE_BYTES + 1)})
        store.record_event("legacy_last")

    active_bytes = store.events_path.read_bytes()
    segment_dir = event_segments_dir(store.events_path)
    segment_dir.mkdir(mode=0o700)
    old_segment = segment_dir / "2026-11-17.jsonl"
    old_bytes = b'{"event_id":"previous","created_at":"2026-11-17T00:00:00Z"}\n'
    old_segment.write_bytes(old_bytes)
    with closing(sqlite3.connect(store.db_path)) as conn:
        preexisting = tuple(conn.execute("SELECT event_id FROM events ORDER BY seq"))

    lane = resolve_storage_lane("local_events")
    assert lane is not None
    request = StorageLaneRequest(
        kind="local_events", home=home, now=yesterday + 86400, cursor={},
        budget=StorageLaneBudget(None, None, time.monotonic() + 5), legal_hold=False,
        include_global_indexes=False, pressure=None, commit=None, config=config,
    )

    sealed = segment_dir / "2026-12-01.jsonl"
    for _ in range(12):
        report = validate_lane_receipt(lane(request))
        if sealed.exists():
            break
        request = replace(request, cursor=report["cursor"])
    assert iter_event_jsonl_paths(store.events_path) == [old_segment, sealed]
    assert old_segment.read_bytes() == old_bytes
    assert sealed.read_bytes() == active_bytes
    assert not store.events_path.exists()
    manifest = json.loads(event_segment_manifest_path(sealed).read_bytes())
    assert manifest["db_identity"] == store._events_db_identity
    assert (manifest["first_event_id"], manifest["last_event_id"]) == (preexisting[0][0], preexisting[-1][0])
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert tuple(conn.execute("SELECT event_id FROM events ORDER BY seq")) == preexisting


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
