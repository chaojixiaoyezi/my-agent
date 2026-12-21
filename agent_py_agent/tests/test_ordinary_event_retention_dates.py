"""合成同户历史目录的保留窗口，只跑正式只读预检。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from agent_py_agent.agent.local_storage.event_segment_proofs import (
    EVENT_SEGMENT_QUARANTINE_DIRNAME,
    quarantined_segments_due,
)

DAY = timedelta(days=1)


@pytest.fixture
def ordinary_segment(tmp_path):
    directory = tmp_path / "event-segments"
    held = directory / EVENT_SEGMENT_QUARANTINE_DIRNAME
    held.mkdir(parents=True)
    source = held / "2026-11-19.jsonl"
    raw = json.dumps({"event_id": "local-owned-event", "created_at": "2026-11-19T12:00:00Z"}) + "\n"
    source.write_text(raw, encoding="utf-8")
    yield directory
    assert source.read_bytes() == raw.encode()


def test_preview_retains_own_segment_when_its_fixture_is_inside_window(ordinary_segment):
    policy_now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    cutoff = policy_now - 30 * DAY
    assert not quarantined_segments_due(ordinary_segment, cutoff.timestamp())


@pytest.mark.parametrize(("month_day", "due"), [(20, False), (22, True)])
def test_regular_policy_observes_utc_day_margin(ordinary_segment, month_day, due):
    policy_now = datetime(2026, 12, month_day, 12, tzinfo=timezone.utc)
    cutoff = policy_now - 30 * DAY
    assert quarantined_segments_due(ordinary_segment, cutoff.timestamp()) is due
