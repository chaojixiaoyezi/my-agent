"""真实宿主维护在保留partial时只推进工具审计投影，不授予退役权。"""
import json
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex
from agent_py_agent.agent.observability.telemetry_ledger import (
    PARTS,
    ToolCallRecord,
    ToolTelemetryLedger,
)
from agent_py_agent.agent.user_space.storage_lanes import LANE_PROJECTION_BINDINGS


def _owner_tick(home, previous, retention, *, now, include_global_indexes, config):
    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.user_space.owner_maintenance import (
        run_owner_storage_maintenance_slice,
    )

    with locked_json_path(home.owner_data_dir / 'maintenance.json'):
        return run_owner_storage_maintenance_slice(home, previous, retention, now=now,
            include_global_indexes=include_global_indexes, state_locked=True, config=config)


# 有任务被保全时只许跑投影；没有保全、只是引用没扫完时，清理照做，索引由清理通道和来源核对一起跟上。
_BOTH_WAYS = pytest.mark.parametrize('held', [True, False], ids=['held', 'retiring'])


def _hold_one_task(home):
    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy

    home.owner_retention_json.parent.mkdir(parents=True, exist_ok=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(legal_hold_task_ids=('kept-task',)).to_dict()))


def test_owner_maintenance_indexes_healthy_calls_past_bad_row_while_retention_partial(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home_paths = replace(ensure_my_agent_home(tmp_path / "home"), owner_id="local/main")
    home = home_paths.owner_home_dir
    stale_cache = home_paths.owner_cache_dir / "old.tmp"
    stale_cache.write_text("retain")
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[], scan_partial=True)
    config = SimpleNamespace(retention_scan_slice_entries=128, retention_scan_slice_bytes=32768, retention_scan_slice_ms=1000)
    def advance(state):
        previous = {"storage_maintenance": state} if state else {}
        return _owner_tick(home_paths, previous, retention, now=200_000,
                                                   include_global_indexes=True, config=config)
    source = Path(home).joinpath(*PARTS, 'tool_calls.jsonl')
    source.parent.mkdir(parents=True, exist_ok=True)
    records = [ToolCallRecord(call_id=str(i), tool_name='read_file', owner_id='local/main', task_id='audit-task').to_dict()
               for i in range(3)]
    raw = (json.dumps(records[0]) + '\n{broken\n' + json.dumps(records[1]) + '\n' + json.dumps(records[2]) + '\n').encode()
    source.write_bytes(raw)
    index = OwnerReadIndex(home)
    before = ToolTelemetryLedger(home, owner_id='local/main').query_retained_tool_calls_page(task_id='audit-task')
    assert before['coverage']['reason'] == 'index_missing'
    from agent_py_agent.agent.user_space.home_index_rebuild import maintain_home_indexes_lane
    from agent_py_agent.agent.user_space.home_indexes import (
        TaskIndexRef,
        register_task_ref,
    )
    from agent_py_agent.agent.user_space.storage_lanes import resolve_storage_lane
    from agent_py_agent.tests.support.home_records import index_rows
    assert resolve_storage_lane('global_indexes') is maintain_home_indexes_lane
    canonical = Path(home) / 'runs' / 'day' / 'canonical'
    (canonical / 'work').mkdir(parents=True)
    (canonical / 'work/state.json').write_text(json.dumps(dict(task_id='canonical', primary_run_id='canonical-run', status='DONE')))
    register_task_ref(home_paths, TaskIndexRef(owner_id='local/main', task_id='canonical',
        task_path=canonical, status='active', title='canonical'))
    state = advance(None)
    assert {'task_call_telemetry', 'global_indexes'} <= set(state['preservation_lanes']['ran'])
    assert 'global_indexes' not in state['preservation_lanes']['fallback_kinds']
    assert index_rows(home_paths.global_index_active_tasks_jsonl, owner_id='local/main')[0]['status'] == 'done'
    assert state['deletion_enabled'] is False
    assert source.read_bytes() == raw
    assert (home_paths.owner_cache_dir / 'old.tmp').exists()
    page = ToolTelemetryLedger(home, owner_id='local/main').query_retained_tool_calls_page(task_id='audit-task')
    assert {row['call_id'] for row in page['rows']} == {'0', '1', '2'}
    assert page['coverage']['skipped_records'] == 1
    assert page['coverage']['record_errors'][0]['code'] == 'invalid_json'
    # 跨实例只读仍披露已跳过坏行，不能靠进程缓存隐藏coverage。
    view = index.capture_view('telemetry', (*PARTS, 'tool_calls.jsonl'))
    assert view['skipped_records'] == 1
    assert view['status'] == 'complete'

    ToolTelemetryLedger(home, owner_id='local/main').record_tool_call(
        ToolCallRecord(call_id='appended', tool_name='read_file', owner_id='local/main', task_id='audit-task'))
    advance(state)
    newer = ToolTelemetryLedger(home, owner_id='local/main').query_retained_tool_calls_page(task_id='audit-task')
    assert {row['call_id'] for row in newer['rows']} == {'0', '1', '2', 'appended'}
    assert newer['coverage']['generation'] == view['generation']


def test_projection_does_not_read_corrupt_retention_or_delete_held_ledger(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.observability.telemetry_ledger import (
        maintain_tool_call_projection_lane,
    )
    from agent_py_agent.agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
        validate_lane_receipt,
    )
    owner = tmp_path / 'owner'
    source = owner.joinpath(*PARTS, 'tool_calls.jsonl')
    source.parent.mkdir(parents=True)
    source.write_text(''.join(json.dumps(ToolCallRecord(call_id=str(i), tool_name='read_file').to_dict()) + '\n'
                              for i in range(7)))
    policy = owner / 'retention.json'
    policy.write_text('{corrupt-policy')
    original = source.read_bytes()
    cursor = {}
    for _ in range(32):
        request = StorageLaneRequest(kind='task_call_telemetry', home=SimpleNamespace(owner_home_dir=owner),
            now=200_000, cursor=cursor, budget=StorageLaneBudget(2, 4096, None),
            legal_hold=True, include_global_indexes=True, pressure=None, commit=lambda op: op())
        receipt = validate_lane_receipt(maintain_tool_call_projection_lane(request))
        assert receipt['items'] <= 2 and receipt['bytes'] <= 4096
        assert not receipt.get('deleted_items', 0)
        cursor = receipt['cursor']
        if receipt['complete']:
            break
    else:
        raise AssertionError('bounded projection must converge')
    assert source.read_bytes() == original
    assert policy.read_text() == '{corrupt-policy'
    view = OwnerReadIndex(owner).capture_view('telemetry', (*PARTS, 'tool_calls.jsonl'))
    assert view['status'] == 'complete'


def test_invalid_rows_consume_budget_and_diagnostics_survive_restart(tmp_path):
    owner = tmp_path / 'owner'
    source = owner.joinpath(*PARTS, 'tool_calls.jsonl')
    source.parent.mkdir(parents=True)
    source.write_text('{bad\n' * 9 + json.dumps(ToolCallRecord(call_id='healthy', tool_name='read_file').to_dict()) + '\n')
    for _ in range(5):
        index = OwnerReadIndex(owner)
        view = index.advance('telemetry', (*PARTS, 'tool_calls.jsonl'), max_rows=2, max_bytes=4096,
                             max_ms=1000, skip_invalid_records=True)
        assert index._last_advance_work['items'] <= 2
    assert view['status'] == 'complete'
    assert view['skipped_records'] == 9
    page = ToolTelemetryLedger(owner).query_retained_tool_calls_page()
    assert [row['call_id'] for row in page['rows']] == ['healthy']
    assert page['coverage']['skipped_records'] == 9
    unchanged = OwnerReadIndex(owner)
    same = unchanged.advance('telemetry', (*PARTS, 'tool_calls.jsonl'), max_rows=2, max_bytes=4096,
                             max_ms=1000, skip_invalid_records=True)
    assert same['generation'] == view['generation']
    assert unchanged._last_advance_work == {'items': 0, 'bytes': 0}


@_BOTH_WAYS
def test_partial_retention_pending_resumes_completed_projection_on_next_real_tick(tmp_path, held):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.home_retention import maintenance_fence
    home = replace(ensure_my_agent_home(tmp_path / 'home'), owner_id='local/main')
    if held:
        _hold_one_task(home)
    source = home.owner_home_dir.joinpath(*PARTS, 'tool_calls.jsonl')
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(json.dumps(ToolCallRecord(call_id='new', tool_name='read_file').to_dict()) + '\n')
    previous = {'storage_maintenance': dict(continuation_pending=True, pending_kinds=['global_indexes'],
        coordinator_lanes={'pending_kinds': ['global_indexes']},
        cursors={'task_call_telemetry': {'complete': True}})}
    maintenance_fence(previous)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[], scan_partial=True)
    config = SimpleNamespace(retention_scan_slice_entries=4, retention_scan_slice_bytes=8192, retention_scan_slice_ms=100)
    state = _owner_tick(home, previous, retention, now=200_000,
        include_global_indexes=True, config=config)
    assert 'task_call_telemetry' in state['preservation_lanes']['ran']
    page = ToolTelemetryLedger(home.owner_home_dir).query_retained_tool_calls_page()
    assert [row['call_id'] for row in page['rows']] == ['new']
    assert state['deletion_enabled'] is False


def _projection_maintenance(tmp_path, monkeypatch, *, intercept=None, held=True):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import storage_lanes
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = replace(ensure_my_agent_home(tmp_path / 'home'), owner_id='local/main')
    if held:
        _hold_one_task(home)
    original = storage_lanes.resolve_storage_lane
    def resolve(kind, *, projection_only=False):
        if kind == 'global_indexes':
            return lambda request: dict(cursor=request.cursor, complete=False, items=0, bytes=0)
        lane = original(kind, projection_only=projection_only)
        return intercept(lane) if intercept is not None and kind == 'task_call_telemetry' else lane
    monkeypatch.setattr(storage_lanes, 'resolve_storage_lane', resolve)
    config = SimpleNamespace(retention_scan_slice_entries=128, retention_scan_slice_bytes=8192,
                             retention_scan_slice_ms=1000)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[], scan_partial=True)
    def tick(state=None):
        return _owner_tick(home, {'storage_maintenance': state} if state else {},
            retention, now=200_000, include_global_indexes=True, config=config)
    return home, tick


def _finish_projection(tick, state=None):
    for _ in range(32):
        state = tick(state)
        assert not state['errors']
        if state['cursors'].get('task_call_telemetry', {}).get('complete'):
            return state
    raise AssertionError('原128条/8192字节投影预算未完成')


@pytest.mark.parametrize('field,invalid', [
    ('projection_source_revisions', None),
    ('projection_source_revisions', []),
    ('projection_source_revisions', 'invalid'),
    ('projection_source_revisions', False),
    ('projection_check_pending', None),
    ('projection_check_pending', 'invalid'),
    ('projection_check_pending', ['unregistered']),
    ('projection_check_pending', ['thread_index'] * (len(LANE_PROJECTION_BINDINGS) + 1)),
])
def test_invalid_projection_revision_state_preserves_source_and_explains_repair(tmp_path, monkeypatch, field, invalid):
    from agent_py_agent.agent.contracts.error_taxonomy import classify_error
    from agent_py_agent.agent.contracts.recovery import RecoveryAction
    from agent_py_agent.agent.user_space import storage_lanes

    home, tick = _projection_maintenance(tmp_path, monkeypatch)
    ledger = ToolTelemetryLedger(home.owner_home_dir)
    ledger.record_tool_call(ToolCallRecord(call_id='preserved', tool_name='read_file'))
    source = home.owner_home_dir.joinpath(*PARTS, 'tool_calls.jsonl')
    before = source.read_bytes()
    monkeypatch.setattr(storage_lanes, 'resolve_storage_lane',
                        lambda *args, **kwargs: pytest.fail('invalid state must not start storage lanes'))
    with pytest.raises(ValueError, match='^INVALID_PROJECTION_SOURCE_REVISIONS:') as caught:
        tick({field: invalid})
    message = str(caught.value)
    assert f'storage_maintenance.{field}' in message
    assert f'actual_type={type(invalid).__name__}' in message
    assert 'storage lanes not started' in message and source.read_bytes() == before
    contract = classify_error(message)
    assert contract.code == 'INVALID_PROJECTION_SOURCE_REVISIONS'
    assert contract.category == 'validation' and contract.retryable is False
    assert contract.recommended_action == RecoveryAction.REPAIR_STRUCTURED_CHECKPOINT_JSON.value
    assert 'maintenance.json' in contract.recovery_hint and '尚未启动' in contract.recovery_hint


def _retained_call_ids(ledger):
    cursor, found = '', set()
    for _ in range(32):
        page = ledger.query_retained_tool_calls_page(cursor=cursor)
        assert page['coverage']['status'] == 'complete'
        found.update(row['call_id'] for row in page['rows'])
        cursor = page['next_cursor']
        if cursor is None:
            return found
    raise AssertionError('规范遥测卷分页未结束')


@_BOTH_WAYS
def test_projection_generation_only_resumes_changed_active_or_sealed_sources(tmp_path, monkeypatch, held):
    home, tick = _projection_maintenance(tmp_path, monkeypatch, held=held)
    ledger = ToolTelemetryLedger(home.owner_home_dir)
    ledger.record_tool_call(ToolCallRecord(call_id='first', tool_name='read_file'))
    state = _finish_projection(tick)
    proof = json.loads(json.dumps(state['projection_source_revisions']))
    unchanged = tick(state)
    assert 'task_call_telemetry' not in unchanged['preservation_lanes']['ran']
    assert unchanged['projection_source_revisions'] == proof
    assert unchanged['pending_kinds'] == ['global_indexes']
    ledger.record_tool_call(ToolCallRecord(call_id='appended', tool_name='read_file'))
    appended = tick(unchanged)
    assert 'task_call_telemetry' in appended['preservation_lanes']['ran']
    assert _retained_call_ids(ledger) == {'first', 'appended'}
    state = _finish_projection(tick, appended)
    sealed = home.owner_home_dir.joinpath(*PARTS, 'tool_calls.0000000000000000001.jsonl')
    sealed.write_text(json.dumps(ToolCallRecord(call_id='sealed', tool_name='read_file').to_dict()) + '\n')
    changed = tick(state)
    assert 'task_call_telemetry' in changed['preservation_lanes']['ran']
    state = _finish_projection(tick, changed)
    assert _retained_call_ids(ledger) == {'first', 'appended', 'sealed'}
    assert state['deletion_enabled'] is False and sealed.exists()
    assert 'task_call_telemetry' not in tick(state)['preservation_lanes']['ran']


@_BOTH_WAYS
def test_projection_completion_does_not_save_a_generation_changed_inside_lane(tmp_path, monkeypatch, held):
    appended = []
    def intercept(lane):
        def advance(request):
            receipt = lane(request)
            if receipt['complete'] and not appended:
                request.run_write(lambda: ToolTelemetryLedger(request.home.owner_home_dir).record_tool_call(
                    ToolCallRecord(call_id='racing-append', tool_name='read_file')))
                appended.append(True)
            return receipt
        if hasattr(lane, 'maintenance_source_revision'):
            advance.maintenance_source_revision = lane.maintenance_source_revision
        return advance
    home, tick = _projection_maintenance(tmp_path, monkeypatch, intercept=intercept, held=held)
    ToolTelemetryLedger(home.owner_home_dir).record_tool_call(ToolCallRecord(call_id='original', tool_name='read_file'))
    state = None
    for _ in range(32):
        state = tick(state)
        if appended:
            break
    assert appended
    if held:
        assert 'task_call_telemetry' in state['pending_kinds']
        assert 'task_call_telemetry' not in state['projection_source_revisions']
    else:  # 清理通道记下的是读之前的代次，读完以后才写进来的下一拍就对不上
        from agent_py_agent.agent.observability.telemetry_ledger import (
            _tool_call_projection_source_revision,
        )

        assert state['projection_source_revisions']['task_call_telemetry']['revision'] != (
            _tool_call_projection_source_revision(home))
        state = tick(state)
    final = _finish_projection(tick, state)
    assert 'task_call_telemetry' in final['projection_source_revisions']
    assert {row['call_id'] for row in ToolTelemetryLedger(home.owner_home_dir).query_retained_tool_calls_page()['rows']} == {
        'original', 'racing-append'}


@pytest.mark.parametrize("portable", [False, True])
def test_projection_generation_probe_is_readonly_and_does_not_create_missing_sources(tmp_path, monkeypatch, portable):
    from agent_py_agent.agent.observability.telemetry_ledger import (
        maintain_tool_call_projection_lane,
    )
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / 'home')
    if portable:
        from agent_py_agent.agent.common import nofollow_fs
        monkeypatch.setattr(nofollow_fs, '_supports_dir_fd', lambda: False)
    monkeypatch.setattr(OwnerReadIndex, '__init__', lambda *args, **kwargs: pytest.fail('probe cannot open or create index'))
    probe = maintain_tool_call_projection_lane.maintenance_source_revision
    assert probe(home) == ['missing']
    assert not home.owner_home_dir.joinpath(*PARTS).exists()
    source = home.owner_home_dir.joinpath(*PARTS, 'tool_calls.jsonl')
    source.parent.mkdir(parents=True)
    source.write_text('immutable fixture')
    before = source.read_bytes()
    stamp = probe(home)
    assert probe(home) == stamp and source.read_bytes() == before
    assert not (home.owner_cache_dir / 'owner_read_index.sqlite3').exists()


def test_projection_probe_failure_stays_pending_without_following_a_symlink(tmp_path, monkeypatch):
    home, tick = _projection_maintenance(tmp_path, monkeypatch)
    outside = tmp_path / 'outside'
    outside.write_text('private outside contents')
    source = home.owner_home_dir.joinpath(*PARTS, 'tool_calls.jsonl')
    source.parent.mkdir(parents=True)
    source.symlink_to(outside)
    state = tick()
    assert state['continuation_pending'] and 'task_call_telemetry' in state['pending_kinds']
    assert 'task_call_telemetry' not in state['projection_source_revisions']
    error = next(row for row in state['errors'] if row['kind'] == 'task_call_telemetry')
    assert 'TELEMETRY_PROJECTION_SOURCE_UNSAFE' in error['error_message']
    assert outside.read_text() == 'private outside contents'
    assert not (home.owner_cache_dir / 'owner_read_index.sqlite3').exists()


def test_projection_directory_continuation_restarts_only_after_membership_change(tmp_path, monkeypatch):
    from agent_py_agent.agent.observability.telemetry_ledger import (
        maintain_tool_call_projection_lane,
    )
    from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

    home, _tick = _projection_maintenance(tmp_path, monkeypatch)
    owner = home.owner_home_dir
    ToolTelemetryLedger(owner).record_tool_call(ToolCallRecord(call_id='active', tool_name='read_file'))
    def advance(cursor):
        return maintain_tool_call_projection_lane(StorageLaneRequest('task_call_telemetry', home, 200_000,
            cursor, StorageLaneBudget(128, 8192, None), False, True, None, lambda op: op()))
    first = advance({})
    assert first['complete'] is True
    unchanged = advance(first['cursor'])
    assert unchanged['cursor']['source_membership_revision'] == first['cursor']['source_membership_revision']
    sealed = owner.joinpath(*PARTS, 'tool_calls.0000000000000000002.jsonl')
    sealed.write_text(json.dumps(ToolCallRecord(call_id='late-sealed', tool_name='read_file').to_dict()) + '\n')
    newer = advance(unchanged['cursor'])
    assert newer['cursor']['source_membership_revision'] != first['cursor']['source_membership_revision']
    for _ in range(32):
        if newer['complete']:
            break
        newer = advance(newer['cursor'])
    assert newer['complete']
    assert _retained_call_ids(ToolTelemetryLedger(owner)) == {'active', 'late-sealed'}
