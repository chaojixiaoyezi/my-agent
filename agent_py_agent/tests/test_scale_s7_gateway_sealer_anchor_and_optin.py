# LLM: scale-s7 回归（scale-s1残留）：历史读口（/result、/progress ACL、POST等待确认、CLI result）经封存索引回读同一终态；
#   轮询热路径（默认读口、本机等待循环、在途/result与ACL）不打开封存索引；句柄换出后按持久化锚点推进到底。
# 模块用途: 用真实终态builder、封存入口与HTTP服务验证读口切换和封存进度。
from __future__ import annotations

import http.client
import json
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import gateway_paths
from agent_py_agent.agent.gateway_parts import owner_retention as archive
from agent_py_agent.agent.gateway_parts.http_handlers import (
    _can_read_finished_request,
    _FinishedRequestAccess,
    _ResultAccessContext,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.local_client_token import ensure_local_client_credential
from agent_py_agent.agent.gateway_parts.owner_retention import gateway_terminal_exists
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import (
    _terminal_gateway_request_payload,
    mark_gateway_terminal_projection_complete,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions
from agent_py_agent.agent.gateway_parts.response_renderer import (
    read_gateway_terminal_envelope_report,
    read_gateway_terminal_response_file,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_client
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists, kept_paths


def _write_chunk(path, data: bytes) -> None:
    if kept_files.will_use_kept(path):
        kept_files.write(path, data)
    else:
        path.write_bytes(data)


# 函数用途: 用原产品builder准备一个已结算、可封存的终态（同test_gateway_receipt_archive._settled）。
def _settled(paths, key='request-a', *, completed_at=1, sealed_chunk_replay=False):
    response = {'id': key, 'ok': True, 'status': 'done', 'ended_at': completed_at, 'output': 'answer'}
    submitted = {'id': key, 'user_id': 'alice', 'prompt': 'hello'}
    if sealed_chunk_replay:
        submitted.update(GatewayAskExecutionOptions(sealed_chunk_replay=True).to_payload())
    payload = _terminal_gateway_request_payload(key, submitted, response)
    write_json_file_atomic(paths.terminal / f'{key}.json', payload)
    write_json_file_atomic(paths.done / f'{key}.json', payload)
    write_json_file_atomic(paths.responses / f'{key}.json', response)
    mark_gateway_terminal_projection_complete(paths, key, response, settlement_pending=False)
    return payload, response


def _seal(paths):
    report = archive.seal_gateway_receipts_slice(paths, before=100, max_entries=64, max_ms=1000)
    assert report['errors'] == []
    return report


def _no_index(*_args, **_kwargs):
    raise AssertionError('hot path must not open the receipt index')


def test_default_owner_maintenance_retires_originals_and_readers_follow(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.concurrency import lock_order
    from agent_py_agent.agent.io import readonly_sqlite, sqlite_pool
    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    payload, _ = _settled(paths)

    class SliceClock:
        now = time.monotonic()

        def monotonic(self):
            return self.now

        def __getattr__(self, name):
            return getattr(time, name)

    # CI 的首片可能耗尽，沿真实车道截止模拟；封存、SQLite 和通用文件锁使用同一单调钟。
    clock = SliceClock()
    for module in (owner_maintenance, archive, json_io, lock_order, readonly_sqlite, sqlite_pool):
        monkeypatch.setattr(module, 'time', clock)
    seal = archive.seal_gateway_receipts_slice
    first_slice = []

    def expire_first_slice(workspace, **options):
        if first_slice or workspace.root != paths.root:
            return seal(workspace, **options)
        clock.now = options['deadline']
        first_slice.append(seal(workspace, **options))
        return first_slice[-1]

    monkeypatch.setattr(archive, 'seal_gateway_receipts_slice', expire_first_slice)
    now = 2_000_000
    result = owner_maintenance.run_owner_retention_if_due(home, now=now, include_global_indexes=False)
    assert result.ran
    state_path = home.owner_data_dir / 'maintenance.json'
    [expired] = first_slice
    assert expired['complete'] is False and expired['scanned_entries'] == 0
    assert expired['errors'] == [] and kept_exists(paths.terminal / 'request-a.json')
    state = json.loads(state_path.read_bytes())
    storage = state['storage_maintenance']
    cursor = storage['cursors']['gateway_terminal']
    assert state['maintenance_partial'] is True and 'gateway_terminal' in storage['pending_kinds']
    while cursor['complete'] is False:
        due = owner_maintenance.owner_retention_maintenance_at(home.owner_home_dir, now=now, marker=state)
        assert due is not None and due >= now
        clock.now += due - now
        now = due
        result = owner_maintenance.run_owner_retention_if_due(home, now=now, include_global_indexes=False)
        assert result.ran, result.status
        state = json.loads(state_path.read_bytes())
        following = state['storage_maintenance']['cursors']['gateway_terminal']
        assert following != cursor, {'resume_after': cursor['resume_after'],
                                     'complete': cursor['complete'], 'errors': len(cursor['errors'])}
        cursor = following
    assert cursor['complete'] is True and not cursor['errors']
    assert not kept_exists(paths.terminal / 'request-a.json')
    assert archive.gateway_terminal_exists(paths, 'request-a.json')
    sealed = read_gateway_terminal_envelope_report(paths.terminal / 'request-a.json', include_sealed=True)
    assert sealed.load_error is None and sealed.payload == payload


def test_envelope_reader_default_keeps_polling_semantics(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    payload, response = _settled(paths)
    _seal(paths)
    terminal = paths.terminal / 'request-a.json'
    assert read_gateway_terminal_response_file(terminal, include_sealed=True) == response
    assert read_gateway_terminal_envelope_report(paths.terminal / 'unknown.json', include_sealed=True).payload == {}
    monkeypatch.setattr(archive, '_receipt_index', _no_index)
    assert read_gateway_terminal_envelope_report(terminal).payload == {}
    assert read_gateway_terminal_response_file(terminal) == {}


def test_progress_acl_and_terminal_lookup_see_sealed_request(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths)
    _seal(paths)
    user = SimpleNamespace(can_access_all_users=False)
    assert _can_read_finished_request(paths, _ResultAccessContext('request-a', 'alice', user)) is _FinishedRequestAccess.ALLOWED
    assert _can_read_finished_request(paths, _ResultAccessContext('request-a', 'bob', user)) is _FinishedRequestAccess.DENIED
    assert _can_read_finished_request(paths, _ResultAccessContext('missing', 'alice', user)) is _FinishedRequestAccess.NOT_FOUND
    before = sorted(str(path) for path in paths.root.rglob('*'))
    assert gateway_terminal_exists(paths, 'request-a.json')
    assert sorted(str(path) for path in paths.root.rglob('*')) == before
    assert not gateway_terminal_exists(paths, 'missing.json')


def test_http_result_serves_sealed_request_and_inflight_poll_skips_index(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths)
    _seal(paths)
    write_json_file_atomic(paths.processing / 'inflight.json', {'id': 'inflight', 'user_id': 'alice', 'prompt': 'hi'})
    root = tmp_path / 'data-root'
    credential = ensure_local_client_credential(root)
    middleware = AuthMiddleware(AuthManager(admin_user_id='admin', auth_enabled=True))
    middleware.set_local_client_credential(credential)
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=root, owner_home_dir=root / 'owners' / 'local' / 'main'))
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent, auth_middleware=middleware))
    server.start()
    try:
        port = server.server.server_address[1]
        status, body = _get(port, '/result/request-a', credential)
        assert status == 200 and body['status'] == 'done' and 'answer' in json.dumps(body), body
        assert not (paths.responses / 'request-a.json').exists() and not (paths.terminal / 'request-a.json').exists()
        monkeypatch.setattr(archive, '_receipt_index', _no_index)
        status, body = _get(port, '/result/inflight', credential)
        assert status == 202, body
    finally:
        server.stop()


def test_local_wait_loop_and_inflight_acl_never_open_the_index(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.request_worker import wait_for_gateway_response

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths)
    _seal(paths)
    write_json_file_atomic(paths.processing / 'inflight.json', {'id': 'inflight', 'user_id': 'alice', 'prompt': 'hi'})
    monkeypatch.setattr(archive, '_receipt_index', _no_index)
    assert wait_for_gateway_response(paths, 'inflight', 0.05) == {}
    user = SimpleNamespace(can_access_all_users=False)
    assert _can_read_finished_request(paths, _ResultAccessContext('inflight', 'alice', user)) is _FinishedRequestAccess.ALLOWED
    assert _can_read_finished_request(paths, _ResultAccessContext('inflight', 'bob', user)) is _FinishedRequestAccess.DENIED


def test_prepared_input_without_target_never_opens_the_index(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.queued_steer_expiry import (
        queued_steer_expiry_response,
        queued_steer_pre_acquire,
    )
    from agent_py_agent.tests.test_scale_s1_gateway_loose_retirement import _prepared_input

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _settled(paths)
    _seal(paths)
    receipt = _prepared_input(paths, 'ordinary')
    assert 'expected_turn_id' not in receipt.prepared_request['metadata']
    monkeypatch.setattr(archive, '_receipt_index', _no_index)
    for _ in range(3):
        assert queued_steer_expiry_response(paths, receipt.prepared_request) is None
        assert queued_steer_pre_acquire(paths, receipt.prepared_request) == ''
        assert read_gateway_terminal_envelope_report(paths.terminal / f'{receipt.request_id}.json').payload == {}
        assert read_gateway_terminal_response_file(paths.terminal / f'{receipt.request_id}.json') == {}


def test_cli_gateway_result_reads_sealed_request(tmp_path, monkeypatch, capsys):
    agent = SimpleAgent(AgentConfig(model_backend='echo', gateway_workspace='gateway',
                                    local_store_path='local_store/local.db', local_store_files_dir='local_store/files',
                                    local_store_events_path='local_store/events.jsonl'), tmp_path)
    paths = gateway_paths(agent)
    _settled(paths)
    _seal(paths)
    monkeypatch.setattr(gateway_client, 'make_agent', lambda _args: agent)
    code = gateway_client.cmd_gateway_result(SimpleNamespace(request_id='request-a', json=True, show_prompt=False))
    assert code == 0 and 'answer' in capsys.readouterr().out


# 函数用途: 按名字排序枚举，让不可封存的年轻终态固定排在目录头部（复现换出后从头重扫的卡死）。
def _sorted_scan(directory):
    with os.scandir(directory) as entries:
        rows = sorted(entries, key=lambda entry: entry.name)
    yield from rows


def test_sealing_resumes_past_unsealable_head_after_iterator_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, '_receipt_scan_entries', _sorted_scan)
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    for index in range(12):
        _settled(paths, f'a-young-{index:02d}', completed_at=10_000)
        _settled(paths, f'b-old-{index:02d}')
    anchor, reports = '', []
    for _ in range(40):
        archive._RECEIPT_SCANS.clear()
        report = archive.seal_gateway_receipts_slice(paths, before=100, max_entries=4, max_ms=1000, resume_after=anchor)
        reports.append(report)
        anchor = report['resume_after']
        if report['complete']:
            break
    assert reports[-1]['complete'] and reports[-1]['resume_after'] == ''
    assert all(row['scanned_entries'] <= 4 and not row['errors'] for row in reports)
    assert sum(row['sealed_requests'] for row in reports) == 12
    assert [p.name for p in kept_paths(paths.terminal, '*.json')] == [f'a-young-{index:02d}.json' for index in range(12)]
    assert all(archive.gateway_terminal_exists(paths, f'b-old-{index:02d}.json') for index in range(12))


def test_vanished_anchor_restarts_from_head_without_claiming_complete(tmp_path):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / 'gateway')
        _settled(paths, 'young', completed_at=10_000)
        archive._RECEIPT_SCANS.clear()
        report = archive.seal_gateway_receipts_slice(paths, before=100, max_entries=4, max_ms=1000, resume_after='gone.json')
        assert not report['complete'] and report['resume_after'] == '' and report['scanned_entries'] == 0
        report = archive.seal_gateway_receipts_slice(paths, before=100, max_entries=4, max_ms=1000, resume_after='')
        assert report['complete'] and report['scanned_entries'] == 1 and (paths.terminal / 'young.json').exists()


def test_owner_lane_cursor_persists_the_resume_anchor(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

    seen = []
    original = archive.seal_gateway_receipts_slice

    def recording(*args, **kwargs):
        seen.append(kwargs.get('resume_after'))
        archive._RECEIPT_SCANS.clear()
        return original(*args, **{**kwargs, 'max_entries': 1})

    monkeypatch.setattr(archive, 'seal_gateway_receipts_slice', recording)
    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    for index in range(3):
        _settled(paths, f'aged-{index}', completed_at=1)
    for tick in range(6):
        run_owner_retention_if_due(home, now=2_000_000 + tick, include_global_indexes=False)
    cursor = json.loads((home.owner_data_dir / 'maintenance.json').read_text())['storage_maintenance']['cursors']
    assert seen[0] == '' and any(seen[1:]), seen
    assert 'resume_after' in cursor['gateway_terminal']


def test_sealer_resumes_past_oversized_record_without_prefix_rescan_loop(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    for idx in range(200):
        _settled(paths, f'young-{idx:04d}', completed_at=10_000)
    _, _ = _settled(paths, 'oversize-old')
    chunk = paths.done / 'oversize-old.chunks.jsonl'
    line = b'{"kind":"progress","text":"' + b'x' * 2000 + b'"}\n'
    _write_chunk(chunk, line * (archive._RECEIPT_MAX_FILE_BYTES // len(line) + 5))
    for idx in range(20):
        _settled(paths, f'tail-{idx:04d}')

    visited = [0]
    is_kept = kept_files.is_enabled(paths.root, scope='gateway')
    if is_kept:
        orig_page = kept_files.older_than_page

        def counting_kept_page(*args, **kwargs):
            page, reached = orig_page(*args, **kwargs)
            visited[0] += len(page)
            return page, reached

        monkeypatch.setattr(kept_files, 'older_than_page', counting_kept_page)
    else:
        def counting_sorted_scan(directory):
            with os.scandir(directory) as stream:
                rows = sorted(
                    stream,
                    key=lambda entry: (0 if entry.name.startswith('young-') else (1 if entry.name.startswith('oversize-') else 2), entry.name),
                )
            for row in rows:
                visited[0] += 1
                yield row

        monkeypatch.setattr(archive, '_receipt_scan_entries', counting_sorted_scan)
    try:
        cursor, passes = '', []
        for _ in range(10):
            report = archive.seal_gateway_receipts_slice(paths, before=100, max_entries=128, max_ms=1000, resume_after=cursor)
            passes.append(report)
            cursor = report['resume_after']
            if report['complete']:
                break
        assert passes[-1]['complete'] is True and passes[-1]['resume_after'] == ''
        assert all(not row['errors'] for row in passes)
        assert sum(row['sealed_requests'] for row in passes) == 20
        assert [item['request_id'] for row in passes for item in row['deferred_requests']] == ['oversize-old']
        # 单轮全扫目录条目不超过一次全量（含锁旁车），不能在 oversize 处跌回 O(P*N) 重扫前缀。
        assert visited[0] <= 2 * 225

        # 第二周期重新从头扫描同样一次走完，不会卡死或反复重扫。
        expected_entries = 1 if is_kept else len(list(paths.terminal.iterdir()))
        visited[0] = 0
        cursor, second_cycle = '', []
        for _ in range(10):
            report = archive.seal_gateway_receipts_slice(paths, before=100, max_entries=128, max_ms=1000, resume_after=cursor)
            second_cycle.append(report)
            cursor = report['resume_after']
            if report['complete']:
                break
        assert second_cycle[-1]['complete'] is True and not any(row['errors'] for row in second_cycle)
        assert [item['request_id'] for row in second_cycle for item in row['deferred_requests']] == ['oversize-old']
        assert visited[0] == expected_entries

        # 逐条换出迭代器场景：defer 后 resume_after 必须越过 oversize-old 推进到底。
        archive._RECEIPT_SCANS.clear()
        for idx in range(5):
            _settled(paths, f'tail-evict-{idx:02d}')
        anchor, evict_reports = '', []
        for _ in range(250):
            archive._RECEIPT_SCANS.clear()
            report = archive.seal_gateway_receipts_slice(paths, before=100, max_entries=1, max_ms=1000, resume_after=anchor)
            evict_reports.append(report)
            anchor = report['resume_after']
            if report['complete']:
                break
        assert evict_reports[-1]['complete'] is True and evict_reports[-1]['resume_after'] == ''
        assert sum(row['sealed_requests'] for row in evict_reports) == 5
        assert kept_exists(paths.terminal / 'oversize-old.json') and kept_exists(chunk)
    finally:
        for it in archive._RECEIPT_SCANS.values():
            it.close()
        archive._RECEIPT_SCANS.clear()


@pytest.mark.parametrize('sealed_chunk_replay', [True, False], ids=['replayable', 'legacy'])
def test_owner_lane_persists_deferred_requests_across_sliced_terminal_passes(
    tmp_path, monkeypatch, sealed_chunk_replay,
):
    from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

    original = archive.seal_gateway_receipts_slice

    def sliced(*args, **kwargs):
        archive._RECEIPT_SCANS.clear()
        return original(*args, **{**kwargs, 'max_entries': 1, 'max_ms': 1000})

    monkeypatch.setattr(archive, 'seal_gateway_receipts_slice', sliced)
    monkeypatch.setattr(archive, '_receipt_scan_entries', _sorted_scan)
    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    _settled(paths, 'a-oversize', sealed_chunk_replay=sealed_chunk_replay)
    chunk = paths.done / 'a-oversize.chunks.jsonl'
    line = b'{"kind":"progress","text":"' + b'x' * 2000 + b'"}\n'
    _write_chunk(chunk, line * (archive._RECEIPT_MAX_FILE_BYTES // len(line) + 5))
    for idx in range(3):
        _settled(paths, f'b-tail-{idx}')
    outbox_path = paths.root / 'client_outbox' / 'empty.json'
    write_json_file_atomic(outbox_path, {'schema_version': 'tui_active_input_outbox.v3', 'entries': {}, 'updated_at': 1})

    state = {}
    for tick in range(12):
        run_owner_retention_if_due(home, now=2_000_000 + tick, include_global_indexes=False,
                                   quota_max_entries=4096, quota_max_ms=1000)
        state = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
        if not state['maintenance_partial']:
            break

    assert state['maintenance_partial'] is False
    gt_cursor = state['storage_maintenance']['cursors']['gateway_terminal']
    assert gt_cursor['complete'] is True and gt_cursor['errors'] == []
    assert [(item['request_id'], item['reason']) for item in gt_cursor['deferred_requests']] == [
        ('a-oversize', 'source_exceeds_read_limit'),
    ]
    assert kept_exists(paths.terminal / 'a-oversize.json') and kept_exists(chunk)
    assert all(archive.gateway_terminal_exists(paths, f'b-tail-{idx}.json') for idx in range(3))
    assert not outbox_path.exists() and (paths.root / 'archive/client_outbox/197001/empty.json').is_file()

    # 下一周期缩小 chunk，并通过正常停机事实确认上一代写者已退出。
    small_chunk = b'{"kind":"progress","text":"small"}\n'
    _write_chunk(chunk, small_chunk)
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    with standalone_lifecycle_guard(paths.root) as lifecycle, gateway_lock_retirement_scope(paths, lifecycle) as drained:
        assert drained
        for tick in range(8):
            result = run_owner_retention_if_due(home, now=2_086_401 + tick, include_global_indexes=False,
                                                quota_max_entries=4096, quota_max_ms=1000)
            if not result.ran:
                break
            state = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
            if not state['maintenance_partial']:
                break
    assert state['maintenance_partial'] is False
    deferred = state['storage_maintenance']['cursors']['gateway_terminal']['deferred_requests']
    if sealed_chunk_replay:
        assert deferred == []
        assert not kept_exists(chunk)
    else:
        assert [(item['request_id'], item['reason']) for item in deferred] == [
            ('a-oversize', 'chunk_reader_drain_unconfirmed'),
        ]
        assert kept_bytes(chunk) == small_chunk
    assert not kept_exists(paths.terminal / 'a-oversize.json')
    assert archive.gateway_terminal_exists(paths, 'a-oversize.json')
    assert archive.lookup_sealed_receipt(paths, chunk.relative_to(paths.root).as_posix()) == small_chunk


# 函数用途: 带本机凭据发一次本机GET并解析JSON。
def _get(port, path, credential):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request('GET', path, headers={'X-Gateway-Token': credential})
        response = connection.getresponse()
        data = response.read()
        return response.status, json.loads(data) if data else {}
    finally:
        connection.close()
