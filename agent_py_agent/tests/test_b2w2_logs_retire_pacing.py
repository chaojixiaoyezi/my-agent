"""B2W2 logs 退役节奏合同：partial 推进判定、通道超额回执的切片轮转、旧库改建事实回执的报告槽。"""
from __future__ import annotations

import json

from agent_py_agent.agent.memory_store import retention_scan_budget
from agent_py_agent.agent.user_space import owner_maintenance, storage_lanes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.home_retention import storage_kind_registry
from agent_py_agent.agent.user_space.owner_maintenance import (
    _partial_progress_token,
    owner_maintenance_due,
    run_owner_retention_if_due,
    run_storage_maintenance_slice,
)

_BEAT = 60
_START = 2_000_000


# 函数用途: 用脚本化回执替身接管 runtime_history 通道，其余通道隔离为一次即完成的替身；返回替身收到的请求记录。
#   扫描与通道时间预算固定得足够大（只按条数切片）：繁忙主机上每拍 runtime_history 都会轮到，整 owner 是否完成
#   只取决于脚本回执，结果确定。
def _scripted_runtime_history(monkeypatch, receipts):
    monkeypatch.setattr(retention_scan_budget, 'RETENTION_SCAN_SLICE_MS', 600_000)
    monkeypatch.setattr(owner_maintenance, '_OWNER_LANE_SLICE_MS', 600_000)
    calls = []

    def scripted(request):
        calls.append(request)
        return json.loads(json.dumps(receipts[min(len(calls), len(receipts)) - 1]))

    def finished(request):
        return {'cursor': dict(request.cursor), 'complete': True, 'items': 0, 'bytes': 0}

    def resolve(kind, *, projection_only=False):
        return scripted if kind == 'runtime_history' and not projection_only else finished

    monkeypatch.setattr(storage_lanes, 'resolve_storage_lane', resolve)
    return calls


# 函数用途: 只含 runtime_history 通道游标与回执的 partial 维护状态，供推进摘要逐项比对。
def _lane_payload(receipt):
    report = {key: value for key, value in receipt.items() if key != 'cursor'}
    return {'maintenance_partial': True,
            'storage_maintenance': {'cursors': {'runtime_history': receipt['cursor']}, 'items': receipt['items'],
                                    'lane_reports': {'runtime_history': report}}}


# 函数用途: 按维护节拍推进一拍，返回持久化的维护状态。
def _beat(home, now):
    run_owner_retention_if_due(home, now=now, include_global_indexes=False, quota_max_entries=4096, quota_max_ms=1000)
    return json.loads((home.owner_data_dir / 'maintenance.json').read_text())


def test_partial_retire_lane_with_progress_is_never_stalled_and_is_due_next_beat(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / 'home')
    shadow = {'tool_operations_retire': 0, 'tool_operations_retire_mode': 'shadow'}
    enforce = {'tool_operations_retire': 0, 'tool_operations_retire_mode': 'enforce'}
    progress = [
        {'cursor': {**shadow, 'tool_operations_retire': 128}, 'items': 128, 'retire_candidates': 100},
        {'cursor': {**shadow, 'tool_operations_retire': 256}, 'items': 128, 'retire_candidates': 100},  # 游标前进
        {'cursor': dict(enforce), 'items': 128, 'retire_candidates': 100},                              # 影子→删除翻转
        {'cursor': {**enforce, 'tool_operations_retire': 128}, 'items': 128, 'retired_tool_operations': 100},
        {'cursor': {**enforce, 'tool_operations_retire': 128}, 'items': 64, 'retired_tool_operations': 50},  # 只有计数前进
    ]
    receipts = [{'complete': False, 'bytes': 0, **row} for row in progress]
    # 推进摘要逐拍看得见游标、模式翻转与计数的推进；完全相同的回执摘要相同（没有推进）。
    tokens = [_partial_progress_token(None, _lane_payload(receipt)) for receipt in receipts]
    assert len(set(tokens)) == len(tokens)
    assert _partial_progress_token(None, _lane_payload(dict(receipts[-1]))) == tokens[-1]
    calls = _scripted_runtime_history(monkeypatch, receipts)

    now = _START
    for index in range(len(progress)):
        state = _beat(home, now)
        assert len(calls) == index + 1
        assert state['maintenance_partial'] is True
        assert state['maintenance_partial_stalled'] is False, index
        # 有推进的 partial 下一拍（60 s）就到期，不等维护周期（24 h），也不等停滞退避。
        assert owner_maintenance_due(home.owner_home_dir, now=now + _BEAT)
        now += _BEAT


def test_lane_reporting_more_items_than_granted_ends_the_slice_and_rotates():
    kinds = [kind.kind for kind in storage_kind_registry()]
    heavy, second, third = kinds[0], kinds[1], kinds[2]
    granted = {heavy: [], second: [], third: []}

    def heavy_lane(cursor, budget):
        granted[heavy].append(budget['items'])
        rows = budget['items'] + 500  # 时间预算内多批：回执条数超过本片给它的额度
        return {'cursor': {'rows': cursor.get('rows', 0) + rows}, 'complete': False, 'items': rows, 'bytes': 0}

    def light(name):
        def lane(cursor, budget):
            granted[name].append(budget['items'])
            return {'cursor': {'rows': cursor.get('rows', 0) + 1}, 'complete': False, 'items': 1, 'bytes': 0}
        return lane

    adapters = {heavy: heavy_lane, second: light(second), third: light(third)}
    state = run_storage_maintenance_slice({}, adapters, max_items=64, max_bytes=1 << 20, max_seconds=5)
    assert state['errors'] == [] and state['partial'] is True
    assert state['items'] == 564
    assert granted == {heavy: [64], second: [], third: []}  # 超额后本片通道循环结束
    assert state['next_kind'] == second                        # 轮转到下一个通道

    state = run_storage_maintenance_slice(state, adapters, max_items=64, max_bytes=1 << 20, max_seconds=5)
    assert state['errors'] == []
    assert granted[second] == [64] and granted[third] == [63]  # 其它通道下一片先跑，不被饿死
    assert granted[heavy] == [64, 62]
    assert all(items > 0 for rows in granted.values() for items in rows)
    assert state['next_kind'] == second


def test_legacy_rebuild_receipt_is_published_verbatim_and_is_not_progress(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / 'home')
    rebuild = {'mode': 'none', 'file_bytes': 585_000_000, 'page_count': 142_822, 'freelist_count': 142_380,
               'reason': 'not_idle', 'last_attempt_at': _START}
    receipts = [
        {'cursor': {'tool_operations_retire': 7}, 'complete': True, 'items': 3, 'bytes': 0,
         'legacy_rebuild': rebuild},
        {'cursor': {'tool_operations_retire': 9}, 'complete': False, 'items': 3, 'bytes': 0,
         'legacy_rebuild': {**rebuild, 'last_attempt_at': _START + 1}},
        {'cursor': {'tool_operations_retire': 11}, 'complete': False, 'items': 3, 'bytes': 0,
         'legacy_rebuild': {**rebuild, 'last_attempt_at': _START + 2}},
        {'cursor': {'tool_operations_retire': 11}, 'complete': False, 'items': 3, 'bytes': 0,
         'legacy_rebuild': {**rebuild, 'file_bytes': 585_004_096, 'last_attempt_at': _START + 3}},
    ]
    calls = _scripted_runtime_history(monkeypatch, receipts)

    # 旧代码：未登记键让通道回执校验失败，事实回执丢失且通道记错误。
    state = _beat(home, _START)
    storage = state['storage_maintenance']
    assert len(calls) == 1
    assert storage['errors'] == []
    assert storage['legacy_rebuild'] == rebuild
    assert storage['lane_reports']['runtime_history']['legacy_rebuild'] == rebuild
    assert 'runtime_history' not in storage['pending_kinds']
    assert state['maintenance_partial'] is False  # 事实回执不是待办，不让维护一直 partial

    # 无变化的完整轮会顺延，新增临时文件让次日维护确实到期。
    temporary = home.owner_home_dir / 'tmp'
    temporary.mkdir(exist_ok=True)
    (temporary / 'new-item').write_bytes(b'new')
    state = _beat(home, _START + 86_400)
    assert len(calls) == 2 and state['maintenance_partial'] is True
    assert state['storage_maintenance']['legacy_rebuild'] == receipts[1]['legacy_rebuild']
    # 只有事实回执变了（文件字节、尝试时刻），游标与计数不变：不算推进，避免自激续拍。
    assert (_partial_progress_token(None, _lane_payload(receipts[2]))
            == _partial_progress_token(None, _lane_payload(receipts[3])))
