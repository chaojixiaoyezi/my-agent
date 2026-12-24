"""同一位用户的普通整理：换了 UTC 日就重新轮到，不改变冷段的周桶。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_r5_idle_sweeps import _fixture


@pytest.mark.parametrize("period", ["day", "week"])
def test_normal_activity_revisits_on_the_next_utc_day(tmp_path, monkeypatch, period):
    context, (owner_id,) = _fixture(tmp_path, 1)
    context.agent.config.cold_segment_period = period
    owner = context.agent.home_paths.owner_home_dir
    registry = context.agent._active_owner_registry
    # Wednesday midnight is inside the same week and month.
    midnight = int(datetime(2026, 12, 23, tzinfo=UTC).timestamp()) * 1_000_000_000
    now = midnight - 1
    monkeypatch.setattr(gateway_loops, "_calendar_time_ns", lambda: now)
    lane = gateway_loops._GatewayStorageMigrationController(context)
    before = lane._period_key()

    registry.note_completed_turn(owner_id)
    lane._owner = lane._next_steady_owner()
    assert lane._owner == owner
    lane._finish_owner()
    registry.note_completed_turn(owner_id)
    assert lane._next_steady_owner() is None

    now = midnight
    assert (lane._period_key() == before) == (period == "week")
    registry.note_completed_turn(owner_id)
    assert lane._next_steady_owner() == owner
