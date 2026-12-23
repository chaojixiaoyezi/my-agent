"""普通私有终态回执/进程日志的留存，不执行控制操作，不启动派工进程。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import log_retention
from agent_py_agent.agent.gateway_parts import control_operation_service as control
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.tests.test_conveyor_m18_control_operation_retention import (
    _receipt,
    _settled_owner,
)

DAY = 86_400


@pytest.fixture(params=['control_receipt', 'dispatch_log'])
def retired_item(tmp_path, request):
    if request.param == 'control_receipt':
        paths = gateway_paths_from_root(tmp_path.resolve())
        written = 1_800_000_000
        item = _receipt(paths, 'ordinary-status', updated_at=written)
        # 只有持久回执。不调用控制业务，也不触碰正在运行的进程。
        def clean(now):
            return control.prune_terminal_control_operations(paths, now=now, retention_days=7, max_ms=500)['removed']

        return item, written + 6 * DAY, clean
    root = _settled_owner(tmp_path)
    folder = tmp_path / 'workspace' / 'background_dispatch'
    folder.mkdir(parents=True)
    item = folder / 'ordinary.log'
    item.write_bytes(b'ordinary fixture')
    info = item.stat()
    log_retention.record_dispatch_log_exit(item, returncode=0, run_ids=['run'], owner_home=root,
                                           attempt_ids={'run': 'attempt'}, expected_identity=(info.st_dev, info.st_ino))
    written = json.loads(item.with_suffix('.exit.json').read_text())['finished_at']

    def clean(now):
        result = log_retention.retire_dispatch_logs_slice(folder, now=now, max_entries=128, max_ms=500)
        assert result['complete']
        return result['deleted']

    return item, written + 29 * DAY, clean


def test_forward_then_back_never_discards_a_recent_item(retired_item):
    item, start, clean = retired_item
    assert clean(start) == 0 and item.is_file()
    assert clean(start + 400 * DAY) == 0 and item.is_file()
    assert clean(start + 400 * DAY + 300) == 0 and item.is_file()
    assert clean(start + 300) == 0 and item.is_file()
    assert clean(start + DAY + 300) == 1 and not item.exists()


def test_cold_month_then_next_day(retired_item):
    item, start, clean = retired_item
    assert clean(start) == 0 and item.is_file()
    assert clean(start + 30 * DAY) == 0 and item.is_file()
    assert clean(start + 30 * DAY + 300) == 0 and item.is_file()
    assert clean(start + 31 * DAY) == 1 and not item.exists()


def test_exactly_two_days_is_an_ordinary_cleanup(retired_item):
    item, start, clean = retired_item
    assert clean(start) == 0 and item.is_file()
    assert clean(start + 2 * DAY) == 1 and not item.exists()


def test_clock_hold_keeps_scanning_nonterminal_receipts(tmp_path):
    paths = gateway_paths_from_root(tmp_path.resolve())
    start = 1_800_000_000
    resolved = _receipt(paths, 'settled', updated_at=start)
    prepared = _receipt(paths, 'pending', state='prepared', updated_at=start)
    control.prune_terminal_control_operations(paths, now=start, retention_days=7, max_ms=500)
    result = control.prune_terminal_control_operations(paths, now=start + 400 * DAY, retention_days=7, max_ms=500)
    assert result['kept_nonterminal'] == 1 and prepared.exists()
    assert result['removed'] == 0 and resolved.exists()
    assert result['preserved_cleanup'] == {'clock_gap_preserved': 1}


def _checkpoint_for(item):
    if item.suffix == '.log':
        return item.parent.parent / '.background_dispatch.retention-clock.json'
    return item.parent.parent / 'projection_state/control_receipt_calendar.json'


def test_gap_booking_survives_a_cold_reader(retired_item):
    item, start, clean = retired_item
    assert clean(start) == 0
    skipped_at = start + 30 * DAY
    assert clean(skipped_at) == 0
    recorded = json.loads(_checkpoint_for(item).read_text())
    assert recorded['last_at'] == recorded['held_at'] == skipped_at
    assert recorded['preserved_gaps'] == 1
    if item.suffix == '.json':
        # 只让本私有根的完成证明变冷；没有后台线程，也不改其它 owner 或主机时钟。
        with control._CONTROL_RETENTION_SCAN_LOCK:
            control._CONTROL_RETENTION_PROOFS.pop(item.parent.parent, None)
    assert clean(skipped_at + 300) == 0 and item.exists()
    assert clean(skipped_at + DAY) == 1 and not item.exists()


def test_preexisting_non_calendar_file_is_kept_with_a_counted_reason(retired_item):
    item, start, _ = retired_item
    checkpoint = _checkpoint_for(item)
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint.open('xb') as target:
        target.write(b'ordinary existing file')
    if item.suffix == '.log':
        result = log_retention.retire_dispatch_logs_slice(item.parent, now=start + 30 * DAY, max_ms=500)
        assert result['deleted'] == 0 and result['complete'] is False
    else:
        result = control.prune_terminal_control_operations(
            gateway_paths_from_root(item.parent.parent), now=start + 30 * DAY, retention_days=7, max_ms=500,
        )
        assert result['removed'] == 0
    assert result['preserved_cleanup'] == {'CLEANUP_CLOCK_UNREADABLE_JSONDecodeError': 1}
    assert checkpoint.read_bytes() == b'ordinary existing file'
    assert item.exists()
