"""发布头 f2fd210cf 的回归红测（Full Tests 50387250533 里 test_uwave_w16 的规范身份负例单跑也红）。

三个打包步骤（回合文件、调度唤醒、监控任务记录）对非规范 owner 范围不打包，和存储通道
（CANONICAL_OWNER_SCOPE_REQUIRED）、候选索引（_advance_candidate_read_index）同一条规则：不猜身份。
这一拍照常返回状态，拒绝原因由通道记在 errors 里。规范身份的本户照常打包。本地（TUI）与飞书两条路。
"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import user_space
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.tests.test_fr_pack_bundles_facts import CHANNELS, _env

PACKS = {'pack_turn_files_slice': 'turn_file_pack', 'pack_wake_ledgers_slice': 'wake_ledger_pack',
         'pack_task_records_slice': 'task_record_pack'}


def _slice(home, monkeypatch):
    monkeypatch.setattr(maintenance, '_owner_pressure', lambda home: None)
    monkeypatch.setattr(maintenance, '_deferred_quota_reconciliation', lambda *a, **k: {'complete': True})
    config = SimpleNamespace(retention_scan_slice_entries=3, retention_scan_slice_bytes=99, retention_scan_slice_ms=8)
    retention = SimpleNamespace(load_errors=[{'error_code': 'MEMORY_RETENTION_POLICY_UNREADABLE'}],
                                applied=False, legal_hold=False, scan_partial=True)
    with locked_json_path(home.owner_data_dir / 'maintenance.json'):
        return maintenance.run_owner_storage_maintenance_slice(home, {}, retention, now=1, state_locked=True,
                                                               config=config, include_global_indexes=True)


@pytest.mark.parametrize('channel', CHANNELS)
def test_non_canonical_owner_scope_packs_nothing(tmp_path, monkeypatch, channel):
    env = _env(tmp_path, channel)
    # 身份缺失、目录也不是默认 local/main 根：飞书用该户真实目录，本地用另建的目录。
    unresolved = env.root if channel == 'feishu' else tmp_path / 'unresolved-owner'
    unresolved.mkdir(exist_ok=True)
    home = replace(env.home, owner_id='', owner_home_dir=unresolved)
    for name in PACKS:
        monkeypatch.setattr(user_space, name,
                            lambda *a, _name=name, **k: pytest.fail(f'{_name} ran for an unresolved owner scope'))
    monkeypatch.setattr(storage_lanes, 'resolve_storage_lane',
                        lambda kind, **kwargs: pytest.fail('invalid scope must not resolve lane'))
    state = _slice(home, monkeypatch)
    assert state['errors'][0]['error_type'] == 'ValueError'
    assert not set(PACKS.values()) & state.keys()


@pytest.mark.parametrize('channel', CHANNELS)
def test_canonical_owner_scope_still_packs(tmp_path, monkeypatch, channel):
    env = _env(tmp_path, channel)
    calls = []
    for name in PACKS:
        monkeypatch.setattr(user_space, name,
                            lambda home, prior, *, _name=name, **k: calls.append((_name, home.owner_id)) or {'pending': False})
    monkeypatch.setattr(storage_lanes, 'resolve_storage_lane',
                        lambda kind, **kwargs: lambda request: dict(cursor={}, complete=True, items=0, bytes=0))
    state = _slice(env.home, monkeypatch)
    assert sorted(name for name, _ in calls) == sorted(PACKS)
    assert {owner for _, owner in calls} == {'local/main' if channel == 'local_main' else env.home.owner_id}
    assert set(PACKS.values()) <= state.keys()
