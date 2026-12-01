"""Perf3 #8：事件轮转判断“今天”与行日期键同为 UTC 口径，本地日期与 UTC 日期不同的时段不再在 8 MiB 处提前封存。"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.local_storage import events as events_module
from agent_py_agent.agent.local_storage.events import (
    event_segments_dir,
    rotate_event_jsonl_if_due_unlocked,
)
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES

# 实压现场时刻 2026-12-01T02:32:36Z：洛杉矶本地日期仍是 2026-11-30。
_UTC_NOW = datetime(2026, 12, 1, 2, 32, 36, tzinfo=timezone.utc).timestamp()


class _LocalToday(date):
    @classmethod
    def today(cls):
        return cls(2026, 11, 30)


@pytest.fixture(autouse=True)
def pst_evening_clock(monkeypatch):
    monkeypatch.setattr(events_module, "time", SimpleNamespace(time=lambda: _UTC_NOW))
    # 宿主本地日期落后 UTC 一天；修复后的模块不再读本地日期，raising=False 让同一探针也能复现旧实现。
    monkeypatch.setattr(events_module, "date", _LocalToday, raising=False)
    monkeypatch.setattr(events_module, "_event_first_day_cache", {})


def _line(created_at: float, index: int, payload: str = "") -> bytes:
    record = {"created_at": created_at, "event_id": f"evt-{index:08d}", "event_type": "probe", "payload": payload}
    return (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")


def _seed(path, *, created_at: float, size: int) -> bytes:
    first, last = _line(created_at, 0), _line(created_at, 2)
    middle = _line(created_at, 1)
    middle = _line(created_at, 1, "x" * (size - len(first) - len(middle) - len(last)))
    content = first + middle + last
    assert len(content) == size
    path.write_bytes(content)
    path.chmod(0o600)
    return content


def _rotate(path):
    with locked_json_path(path):
        return rotate_event_jsonl_if_due_unlocked(path)


def test_same_utc_day_stream_past_slice_stays_active_while_local_date_lags(tmp_path):
    path = tmp_path / "events.jsonl"
    content = _seed(path, created_at=_UTC_NOW - 60, size=STORAGE_LANE_SLICE_BYTES + 4096)
    assert _rotate(path) is None
    assert _rotate(path) is None
    assert path.read_bytes() == content
    assert not event_segments_dir(path).exists()


def test_public_append_does_not_seal_same_utc_day_stream_at_slice_bytes(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    seeded = _seed(store.events_path, created_at=_UTC_NOW - 60, size=STORAGE_LANE_SLICE_BYTES + 4096)
    event = store.record_event("after_slice")
    assert not event_segments_dir(store.events_path).exists()
    active = store.events_path.read_bytes()
    assert active.startswith(seeded)
    assert json.loads(active.splitlines()[-1])["event_id"] == event.event_id


def test_previous_utc_day_stream_rotates_at_slice_under_its_own_day(tmp_path):
    path = tmp_path / "events.jsonl"
    content = _seed(path, created_at=_UTC_NOW - 86400, size=STORAGE_LANE_SLICE_BYTES + 4096)
    sealed = _rotate(path)
    assert sealed == event_segments_dir(path) / "2026-11-30.jsonl"
    assert sealed.read_bytes() == content
    assert not path.exists()


def test_same_day_byte_cap_still_seals_under_the_utc_day(tmp_path, monkeypatch):
    monkeypatch.setattr(events_module, "EVENT_JSONL_SAME_DAY_ROTATE_BYTES", STORAGE_LANE_SLICE_BYTES + 4096)
    path = tmp_path / "events.jsonl"
    content = _seed(path, created_at=_UTC_NOW - 60, size=STORAGE_LANE_SLICE_BYTES + 4096)
    sealed = _rotate(path)
    assert sealed == event_segments_dir(path) / "2026-12-01.jsonl"
    assert sealed.read_bytes() == content
