"""只给私有 owner 的正常清理入口传入日历时间，不改主机时钟。"""
from __future__ import annotations

import json
import os

import pytest

from agent_py_agent.agent.common import cleanup_calendar
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

DAY = 86_400
START = 1_800_000_000


@pytest.fixture(params=['tui', 'feishu'])
def owner(tmp_path, request):
    base = ensure_my_agent_home(tmp_path / 'home')
    if request.param == 'feishu':
        identity = OwnerIdentity.provider_user('feishu', 'clock-check')
        return home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    return base


def marker(home):
    return home.owner_data_dir / 'maintenance.json'


def seed(home, **fields):
    marker(home).write_text(json.dumps({'last_attempt_at': START, **fields}), encoding='utf-8')


def piece(path, timestamp):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('clock fixture', encoding='utf-8')
    os.utime(path, (timestamp, timestamp))
    return path


def test_jump_ahead_then_correct_preserves_snapshot_and_temporary_file(owner):
    seed(owner, maintenance_partial=True)
    snapshot = piece(owner.owner_home_dir / 'memory_archive/snapshots/context_bundles/2027-01-15/turn.md', START)
    temporary = piece(owner.owner_tmp_dir / 'turn.tmp', START)
    jumped = START + 400 * DAY
    maintenance.run_owner_retention_if_due(owner, now=jumped)
    assert snapshot.exists() and temporary.exists()
    assert maintenance.owner_retention_maintenance_at(owner.owner_home_dir, now=jumped + 300) == jumped + DAY
    maintenance.run_owner_retention_if_due(owner, now=jumped + 300)
    corrected = START + 300
    assert maintenance.owner_retention_maintenance_at(owner.owner_home_dir, now=corrected) == corrected
    maintenance.run_owner_retention_if_due(owner, now=corrected)
    assert snapshot.exists() and temporary.exists()
    assert not list((owner.owner_trash_dir / 'retention').glob('*/*'))
    assert json.loads(marker(owner).read_text())['last_daily_cleanup_at'] == corrected
    assert maintenance.owner_retention_maintenance_at(owner.owner_home_dir, now=corrected) <= corrected + DAY


def test_month_offline_first_pass_preserves_then_daily_cleaning_returns(owner):
    seed(owner)
    temporary = piece(owner.owner_tmp_dir / 'offline.tmp', START)
    first = START + 30 * DAY
    result = maintenance.run_owner_retention_if_due(owner, now=first)
    assert temporary.exists()
    assert result.status == 'clock_gap_preserved'
    doc = json.loads(marker(owner).read_text())
    assert doc['last_attempt_at'] == first
    assert doc['clock_gap_preserved_count'] == 1
    assert not doc.get('last_success_at')
    assert maintenance.owner_retention_maintenance_at(owner.owner_home_dir, now=first + 1) == first + DAY
    maintenance.run_owner_retention_if_due(owner, now=first + DAY)
    assert not temporary.exists()


@pytest.mark.parametrize('days', [1, 2])
def test_regular_day_and_exact_two_day_boundary_still_clean(owner, days):
    seed(owner)
    temporary = piece(owner.owner_tmp_dir / 'expired.tmp', START - 9 * DAY)
    result = maintenance.run_owner_retention_if_due(owner, now=START + days * DAY)
    assert result.apply_outcome == 'applied'
    assert not temporary.exists()


@pytest.mark.parametrize('future_attempt', [True, False])
def test_legacy_future_marker_replans_from_today_without_reusing_future_cursors(owner, future_attempt):
    future = START + 400 * DAY
    seed(owner, schema_generation=1, maintenance_epoch=23, retention_decision_epoch=23, extension_note="keep",
         last_attempt_at=future if future_attempt else START, last_daily_cleanup_at=future, last_success_at=future,
         storage_maintenance={'schema_generation': 1, 'maintenance_epoch': 23, 'pass_started_at': future})
    temporary = piece(owner.owner_tmp_dir / 'recent.tmp', START)
    assert maintenance.owner_retention_maintenance_at(owner.owner_home_dir, now=START) == START
    assert maintenance.run_owner_retention_if_due(owner, now=START).apply_outcome == 'applied'
    doc = json.loads(marker(owner).read_text())
    assert doc['extension_note'] == 'keep'
    assert doc['last_attempt_at'] == doc['last_daily_cleanup_at'] == START
    assert doc['maintenance_epoch'] == doc['storage_maintenance']['maintenance_epoch'] == 24
    assert doc['storage_maintenance']['pass_started_at'] == START
    assert temporary.exists()


def test_a_wrong_date_right_after_a_kept_day_keeps_once_more(owner):
    seed(owner)
    snapshot = piece(owner.owner_home_dir / 'memory_archive/snapshots/context_bundles/2027-01-15/turn.md', START + 13 * DAY)
    temporary = piece(owner.owner_tmp_dir / 'turn.tmp', START + 13 * DAY)
    assert maintenance.run_owner_retention_if_due(owner, now=START + 13 * DAY).status == 'clock_gap_preserved'
    wrong = START + 413 * DAY
    assert maintenance.run_owner_retention_if_due(owner, now=wrong).status == 'clock_gap_preserved'
    assert snapshot.exists() and temporary.exists()
    corrected = START + 14 * DAY
    maintenance.run_owner_retention_if_due(owner, now=corrected)
    assert snapshot.exists() and temporary.exists()


def test_a_person_who_is_reached_every_third_day_is_still_cleaned():
    day, last, held, seen = cleanup_calendar.DAY_SECONDS, 0.0, None, []
    for visit in range(1, 7):
        now = visit * 3 * day
        due, reason = cleanup_calendar.cleanup_date(last, held, now)
        assert due <= now
        seen.append(reason)
        last, held = now, now if reason == "clock_gap_preserved" else None
    assert seen == ["ordinary", "clock_gap_preserved", "clock_resume", "clock_gap_preserved", "clock_resume", "clock_gap_preserved"]
