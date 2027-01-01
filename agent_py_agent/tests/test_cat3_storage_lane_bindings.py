"""历史通道按真实登记与维护入口调度，领域模块保持惰性加载。"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.user_space import home_retention, owner_maintenance, storage_lanes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

_HISTORY_LANES = ("runtime_history", "gateway_history", "gateway_input_refs")
_ORIGINAL_EVICTION_ORDER = (
    "display_archives", "conversation_messages", "compact_checkpoints", "local_events",
    "conversation_ledgers", "tool_outputs", "subagents", "asset_auxiliary", "task_workspaces",
    "session_task_payloads", "process_sessions",
)
_RUNTIME_COUNTERS = ("slimmed", "deleted_events", "deleted_llm_records")


@pytest.mark.parametrize(("kind", "module", "name"), [
    ("runtime_history", "runtime_db.history_retention", "maintain_runtime_history_lane"),
    ("gateway_history", "gateway_parts.gateway_history_index", "maintain_gateway_history_lane"),
    ("gateway_input_refs", "gateway_parts.input_turn_retention", "maintain_input_turn_refs_lane"),
])
def test_history_lanes_resolve_existing_domain_entrypoints(kind, module, name):
    lane = storage_lanes.resolve_storage_lane(kind)
    assert callable(lane)
    assert lane.__module__ == "agent_py_agent.agent." + module
    assert lane.__name__ == name


def test_storage_lane_import_does_not_load_history_domains():
    script = """
import sys
from agent_py_agent.agent.user_space import storage_lanes
assert 'runtime_history' in storage_lanes.LANE_BINDINGS
assert 'gateway_history' in storage_lanes.LANE_BINDINGS
assert 'agent_py_agent.agent.runtime_db.history_retention' not in sys.modules
assert 'agent_py_agent.agent.gateway_parts.gateway_history_index' not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_history_lanes_append_without_reordering_existing_eviction_lanes():
    actual_order = storage_lanes.LANE_EVICTION_ORDER
    assert actual_order == (*_ORIGINAL_EVICTION_ORDER, *_HISTORY_LANES, "usage_sources",
                            "global_indexes", "task_call_telemetry", "thread_index", "outbox_delivery")


def test_history_registration_reduces_unbound_kinds_through_real_dispatch(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    registry = {kind.kind: kind for kind in home_retention.storage_kind_registry()}
    assert tuple(registry)[32+4:32+4+len(_HISTORY_LANES)] == _HISTORY_LANES
    assert tuple(registry)[-3:] == ("usage_sources", "task_call_telemetry", "thread_index")
    for name in ("runtime_events", "gateway_logs", *_HISTORY_LANES):
        assert "policy-delete" in registry[name].actions
    assert registry["runtime_events"].policy_ref == "audit_days / tool_output_days_after_terminal after terminal"

    def adapter(kind):
        lane = storage_lanes.resolve_storage_lane(kind)
        assert callable(lane)

        def step(cursor, budget):
            request = storage_lanes.StorageLaneRequest(kind, home, 200 * 86400, cursor,
                storage_lanes.StorageLaneBudget(budget["items"], budget["bytes"], budget["deadline"]),
                False, False, None, None)
            return storage_lanes.validate_lane_receipt(lane(request))
        return step

    adapters = {kind: adapter(kind) for kind in storage_lanes.LANE_BINDINGS}
    previous = owner_maintenance.run_storage_maintenance_slice({},
        {kind: lane for kind, lane in adapters.items() if kind not in _HISTORY_LANES}, max_seconds=0)
    current = owner_maintenance.run_storage_maintenance_slice({}, adapters, max_seconds=0)
    assert not previous["errors"] and not current["errors"]
    assert set(previous["unbound_kinds"]) - set(current["unbound_kinds"]) == set(_HISTORY_LANES)
    assert len(current["unbound_kinds"]) == len(previous["unbound_kinds"]) - len(_HISTORY_LANES)


@pytest.mark.parametrize("value", [0, 3])
def test_runtime_history_receipt_counters_keep_valid_nonnegative_integers(value):
    receipt = {"cursor": {}, "complete": True, "items": 3, "bytes": 0,
               **dict.fromkeys(_RUNTIME_COUNTERS, value)}
    checked = storage_lanes.validate_lane_receipt(receipt)
    assert checked == receipt and checked is not receipt


@pytest.mark.parametrize("field", _RUNTIME_COUNTERS)
@pytest.mark.parametrize("value", [-1, True, False, 1.5, "1", None])
def test_runtime_history_receipt_counters_reject_invalid_types(field, value):
    with pytest.raises(ValueError, match="^invalid_storage_lane_receipt$"):
        storage_lanes.validate_lane_receipt({"cursor": {}, "complete": True, "items": 0, "bytes": 0, field: value})


def test_runtime_history_receipt_still_rejects_unknown_fields():
    with pytest.raises(ValueError, match="^invalid_storage_lane_receipt$"):
        storage_lanes.validate_lane_receipt({"cursor": {}, "complete": True, "items": 0, "bytes": 0,
                                             "slimmed": 0, "unregistered_counter": 0})


@pytest.mark.parametrize('single_adapter_slice', [False, True])
def test_owner_maintenance_publishes_both_real_history_lane_receipts(tmp_path, monkeypatch, single_adapter_slice):
    from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path
    from agent_py_agent.agent.user_space.owner_resolver import (
        home_paths_with_owner,
        resolve_owner_home,
    )
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    from agent_py_agent.tests.test_cat3_runtime_history_retention import _event, _llm, _run, _tool

    home = ensure_my_agent_home(tmp_path / "home")
    home = home_paths_with_owner(home, resolve_owner_home(home.root))
    repo = RuntimeRepository(runtime_db_path(home.owner_home_dir))
    with closing(sqlite3.connect(repo.db_path)) as conn:
        _run(conn)
        _tool(conn)
        _event(conn, "expired-event")
        _llm(conn, "expired-call", owner=home.owner_id)
        conn.commit()
    root = runtime_paths_for_agent(None, home.owner_home_dir, home)["gateway_workspace"]
    index = GatewayHistoryIndex(gateway_paths_from_root(root))
    with index.connection():
        pass

    # 只提供已完成的保留报告；调度、领域策略、数据库写入和回执校验均用真实实现。
    retention = SimpleNamespace(applied=True, legal_hold=False, load_errors=[])
    # 本例只续3个真实history域；已完成投影的能力/来源证明来自当前真实只读协议，而非省略后触发补读。
    projection_sources = {}
    for kind in storage_lanes.LANE_PROJECTION_BINDINGS:
        lane = storage_lanes.resolve_storage_lane(kind, projection_only=True)
        probe = getattr(lane, 'maintenance_source_revision', None)
        projection_sources[kind] = ({'supported': True, 'revision': probe(home)}
                                    if callable(probe) else {'supported': False})
    previous = {"storage_maintenance": {"continuation_pending": True, "pending_kinds": list(_HISTORY_LANES),
                                        "projection_source_revisions": projection_sources}}
    if single_adapter_slice:
        run_slice = owner_maintenance.run_storage_maintenance_slice
        def yielded_slice(*args, **kwargs):
            checks = 0
            def should_yield():
                nonlocal checks
                checks += 1
                return checks > 1
            return run_slice(*args, **kwargs, should_yield=should_yield)
        monkeypatch.setattr(owner_maintenance, 'run_storage_maintenance_slice', yielded_slice)

    # 回执只描述本片；真实fsync可能耗尽额度，按同一pending/next_kind继续，不能要求一片走完整轮。
    reports, completed, fallbacks = {}, set(), set()
    runtime_totals = dict.fromkeys((*_RUNTIME_COUNTERS, 'bytes'), 0)
    for _ in range(len(_HISTORY_LANES) * 8):
        state = owner_maintenance.run_owner_storage_maintenance_slice(home, previous, retention,
            now=200 * 86400, quota_max_ms=1000, quota_max_entries=4096)
        assert not state['errors']
        fallbacks.update(state['lane_fallback_kinds'])
        for kind, report in state['lane_reports'].items():
            # S8-1 起 runtime_history 的 owner 报告另带追赶节拍，不属于共享通道回执的固定字段，拆出后再校验回执。
            report = dict(report)
            pacing = {key: report.pop(key) for key in ('catchup_rounds', 'paused_for_headroom') if key in report}
            assert not pacing or kind == 'runtime_history'
            receipt = {'cursor': state['cursors'][kind], **report}
            assert storage_lanes.validate_lane_receipt(receipt) == receipt
            assert {'cursor', 'complete', 'items', 'bytes'} <= receipt.keys()
            reports[kind] = receipt
            if receipt['complete']:
                completed.add(kind)
            if kind == 'runtime_history':
                for key in runtime_totals:
                    runtime_totals[key] += receipt.get(key, 0)
        if not state['continuation_pending']:
            break
        previous = {'storage_maintenance': state}
    assert not state['continuation_pending'], state
    assert set(reports) == completed == set(_HISTORY_LANES)
    assert not set(_HISTORY_LANES).intersection(fallbacks)
    assert all(receipt['complete'] for receipt in reports.values())
    assert runtime_totals['slimmed'] == runtime_totals['deleted_events'] == runtime_totals['deleted_llm_records'] == 1
    assert runtime_totals['bytes'] > 0


@pytest.mark.parametrize('zero_budget', [False, True])
def test_projection_check_only_survives_outer_yield_without_running_completed_domains(
    tmp_path, monkeypatch, zero_budget,
):
    from agent_py_agent.agent.user_space.owner_resolver import (
        home_paths_with_owner,
        resolve_owner_home,
    )

    home = ensure_my_agent_home(tmp_path / 'home')
    home = home_paths_with_owner(home, resolve_owner_home(home.root))
    called, resolved = [], []
    def resolve(kind, **kwargs):
        resolved.append(kind)
        def lane(request):
            called.append(kind)
            return {'cursor': {}, 'complete': True, 'items': 1, 'bytes': 0}
        return lane
    monkeypatch.setattr(storage_lanes, 'resolve_storage_lane', resolve)
    monkeypatch.setattr(owner_maintenance, '_owner_pressure', lambda home: None)
    monkeypatch.setattr(owner_maintenance, '_deferred_quota_reconciliation', lambda *args, **kwargs: {'complete': True})
    retention = SimpleNamespace(applied=True, legal_hold=True, load_errors=[], scan_partial=True)
    config = SimpleNamespace(retention_scan_slice_entries=128, retention_scan_slice_bytes=8192,
                             retention_scan_slice_ms=1000)
    # 保全模式只跑投影，完整的投影仅保留待复核身份。
    pending = ['process_sessions']
    projection_checks = {'task_call_telemetry', 'thread_index'}
    previous = {'storage_maintenance': {
        'continuation_pending': True,
        'pending_kinds': pending,
        'next_kind': 'global_indexes',
        'retention_deletion_safe': False,
        'preservation_lanes': {'pending_kinds': pending},
        'projection_source_revisions': {'process_sessions': {'supported': False}},
    }}
    run_slice = owner_maintenance.run_storage_maintenance_slice
    def one_adapter(*args, **kwargs):
        if zero_budget and args[1]:
            for kind, step in args[1].items():
                if kind not in storage_lanes.LANE_PROJECTION_BINDINGS:
                    continue
                receipt = step({}, {'items': 0, 'bytes': 0, 'deadline': float('inf')})
                assert receipt == {'cursor': {}, 'complete': False, 'items': 0, 'bytes': 0}
            return run_slice(*args, **kwargs, should_yield=lambda: True)
        checks = 0
        def should_yield():
            nonlocal checks
            checks += 1
            return checks > 1
        return run_slice(*args, **kwargs, should_yield=should_yield)
    options = dict(now=200_000, config=config, include_global_indexes=True, state_locked=True)
    with monkeypatch.context() as small:
        small.setattr(owner_maintenance, 'run_storage_maintenance_slice', one_adapter)
        first = owner_maintenance.run_owner_storage_maintenance_slice(home, previous, retention, **options)
    assert not first['errors'] and called == []
    if zero_budget:
        assert resolved == [], '外层零额度不得提前发现来源协议或解析领域'
    assert projection_checks <= set(first['projection_check_pending'])
    second = owner_maintenance.run_owner_storage_maintenance_slice(
        home, {'storage_maintenance': first}, retention, **options)
    assert not second['errors'] and not second['continuation_pending']
    assert second['projection_check_pending'] == []
    assert called == pending
    assert second['preservation_lanes']['ran'] == pending
    assert second['deletion_enabled'] is False

    called.clear()
    resolved.clear()
    deletion_safe = {'storage_maintenance': {
        **previous['storage_maintenance'],
        'retention_deletion_safe': True,
        'completed': sorted(projection_checks | {'global_indexes'}),
    }}
    complete_retention = SimpleNamespace(applied=True, legal_hold=False, load_errors=[], scan_partial=False)
    state = owner_maintenance.run_owner_storage_maintenance_slice(home, deletion_safe, complete_retention, **options)
    assert not state['errors'] and not state['continuation_pending']
    assert state['retention_deletion_safe'] is True
    assert state['projection_check_pending'] == []
    assert resolved == called == state['completed'] == pending
