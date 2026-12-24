"""单进程只回收自己的过期请求，保留仍带旧执行来源的原始记录。"""
import errno
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention, recovery, terminal_closeout_intent
from agent_py_agent.agent.gateway_parts.io import (
    gateway_request_deadline_scope,
    read_json_file,
    write_gateway_request,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery import (
    _deferred_closeout_moot,
    _RecoveryContext,
    recover_gateway_processing_requests_report,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.gateway_parts.terminal_closeout_due import due_terminal_closeouts
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity


@pytest.mark.parametrize('legacy_found', [True, False])
def test_terminal_existence_reserves_a_legacy_locator_probe(tmp_path, monkeypatch, legacy_found):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    (paths.root / 'archive').mkdir(parents=True, exist_ok=True)
    clock = [10.0]
    outer_deadline = 10.075
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    packed_error = BlockingIOError(errno.EAGAIN, '新版定位器本次未完成')
    probes = []
    relative_path = (paths.terminal / 'original.json').relative_to(paths.root).as_posix()

    def packed_times_out(paths, relative, deadline):
        assert probes == [('legacy', relative_path)] and clock[0] < deadline == outer_deadline
        probes.append(('packed', relative))
        clock[0] = deadline
        raise packed_error

    def probe_legacy(paths, relative, *, deadline):
        assert clock[0] < deadline < outer_deadline
        probes.append(('legacy', relative))
        return ('segment', 0, 1, 'digest') if legacy_found else None

    monkeypatch.setattr(owner_retention, '_packed_terminal_bytes', packed_times_out)
    monkeypatch.setattr(owner_retention, '_sealed_receipt_row', probe_legacy)
    with gateway_request_deadline_scope(0, enqueued_at=outer_deadline, cleanup=True):
        if legacy_found:
            assert owner_retention.gateway_terminal_exists(paths, 'original.json')
            assert probes == [('legacy', relative_path)]
        else:
            with pytest.raises(BlockingIOError) as caught:
                owner_retention.gateway_terminal_exists(paths, 'original.json')
            assert caught.value is packed_error
            assert probes == [('legacy', relative_path), ('packed', relative_path)]


@pytest.mark.parametrize('owner', [OwnerIdentity.local_main(), OwnerIdentity.provider_user('feishu', 'ou-active')])
@pytest.mark.parametrize('lease', ['active', 'stale', 'unknown'])
def test_processing_skips_cold_terminal_storage_only_for_live_lease(tmp_path, monkeypatch, owner, lease):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / 'gateway')
        ensure_gateway_folders(paths)
        queued = write_gateway_request(paths, {
            'id': 'gwreq-active-lease', 'kind': 'ask', 'prompt': '按租约核对请求', 'save': False,
            'metadata': {REQUEST_OWNER_KEY: asdict(owner)},
        })
        claim = claim_request(paths, queued)
        if lease == 'unknown':
            payload = read_json_file(claim.path)
            payload['lease_process'] = {'worker': 'C', 'generation': '', 'mode': 'process'}
            payload['lease_process_identity']['host_id'] += '-unobserved'
            write_json_file_atomic(claim.path, payload)
        before = claim.path.read_bytes()
        probes = []

        def unavailable_archive(*args, **kwargs):
            probes.append(args)
            raise PermissionError(errno.EACCES, '归档定位器暂不可读')

        monkeypatch.setattr(owner_retention, 'sealed_receipt_exists', unavailable_archive)
        context = _RecoveryContext(time.time() + (100 if lease == 'stale' else 0), 3, 90, False, None, None)
        report = recover_gateway_processing_requests_report(paths, params=context)

        if lease != 'active':
            [error] = report.load_errors
            assert error['error_code'] == 'GATEWAY_TERMINAL_DURABILITY_PENDING'
            assert error['phase'] == 'canonical_presence' and error['terminal_published'] is None
            assert len(probes) == 1
        else:
            assert report.load_errors == [] and probes == []
        assert report.summary['checked'] == 1 and report.summary['requeued'] == 0
        assert claim.path.read_bytes() == before and not queued.exists()


def test_deferred_closeout_reads_original_intent_before_archive(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    ensure_gateway_folders(paths)
    request_id, queued, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt='恢复原终态意图', save=False))
    claim = claim_request(paths, queued)
    payload = read_json_file(claim.path)
    response = {'id': request_id, 'ok': True, 'status': 'done'}
    assert terminal_closeout_intent.retain_terminal_closeout(paths, payload, response) is not None

    def unavailable_archive(*args, **kwargs):
        pytest.fail('存在原终态意图时，定向发现不能依赖冷归档')

    monkeypatch.setattr(owner_retention, 'sealed_receipt_exists', unavailable_archive)
    context = _RecoveryContext(time.time() + 100, 3, 90, False, None, None)
    assert not _deferred_closeout_moot(paths, claim.path, payload, context)


@pytest.mark.parametrize('live', [False, True])
def test_selected_recovery_can_probe_legacy_receipt_as_slice_expires(tmp_path, monkeypatch, live):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / 'gateway')
        ensure_gateway_folders(paths)
        _, queued, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt='核对近时限的原终态', save=False))
        claim = claim_request(paths, queued)
        before = claim.path.read_bytes()
        relative = (paths.terminal / claim.path.name).relative_to(paths.root).as_posix()
        archive = paths.root / 'archive'
        archive.mkdir(exist_ok=True)
        (archive / 'receipts-manifest.json').write_text('{}', encoding='utf-8')
        with closing(sqlite3.connect(archive / 'receipts-index.sqlite3')) as index, index:
            index.execute(owner_retention._RECEIPT_TABLE_SQL)
            index.execute('INSERT INTO receipts VALUES (?,?,?,?,?)', (relative, 'segment', 0, 1, 'digest'))
        clock = [10.0]
        slice_deadline = 10.075
        budget = recovery._TERMINAL_RECOVERY_FINAL_IO_SECONDS
        monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
        read = recovery.read_json_file_report
        exact_probe = owner_retention._sealed_receipt_row
        probes = []
        deferred = []

        def expires_after_read(*args, **kwargs):
            report = read(*args, **kwargs)
            clock[0] = slice_deadline
            return report

        def exact_legacy_probe(paths, relative, *, deadline):
            assert clock[0] == slice_deadline < deadline <= slice_deadline + budget
            probes.append(relative)
            row = exact_probe(paths, relative, deadline=deadline)
            assert row == ('segment', 0, 1, 'digest')
            return row

        def packed_probe(*args, **kwargs):
            pytest.fail('外层恢复片到期后不能读取新版分段')

        monkeypatch.setattr(recovery, 'read_json_file_report', expires_after_read)
        monkeypatch.setattr(owner_retention, '_sealed_receipt_row', exact_legacy_probe)
        monkeypatch.setattr(owner_retention, '_packed_terminal_bytes', packed_probe)
        context = _RecoveryContext(
            time.time() + (0 if live else 100), 3, 90, False, None, None, sealed_receipt_probe_seconds=budget,
        )
        report = recovery._recover_processing_paths(
            paths, iter([claim.path]), context, deadline=slice_deadline, retry=deferred.append,
        )
        assert probes == ([] if live else [relative])
        assert not report.load_errors
        due, _ = due_terminal_closeouts(paths)
        if live:
            assert deferred == [claim.path] and not due
        else:
            assert not deferred
            assert [(entry.request_id, entry.attempt_id) for entry in due] == [
                (claim.request_id, claim.execution_attempt_id),
            ]
        assert report.summary['checked'] == 1 and report.summary['requeued'] == report.summary['archived'] == 0
        assert claim.path.read_bytes() == before and not queued.exists()


@pytest.mark.parametrize('marker', ['ordinary', 'owner_only', 'full_route', 'partial_route', 'null_route', 'binding_only'])
def test_processing_recovery_keeps_old_source_and_accepts_ordinary_owner(tmp_path, monkeypatch, marker):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    ensure_gateway_folders(paths)
    if marker == 'owner_only':
        request_id = 'gwreq-bound'
        queued = write_gateway_request(paths, {
            'id': request_id, 'kind': 'ask', 'prompt': '恢复同一请求', 'save': False,
            'metadata': {REQUEST_OWNER_KEY: asdict(OwnerIdentity.local_main())},
        })
    else:
        request_id, queued, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt='恢复同一请求', save=False))
    claim = claim_request(paths, queued)
    payload = read_json_file(claim.path)
    if marker == 'full_route':
        payload['route'] = {'c_run_id': 'old', 'worker': 0}
    elif marker == 'partial_route':
        payload['route'] = {'c_run_id': 'old'}
    elif marker == 'null_route':
        payload['route'] = None
    elif marker == 'binding_only':
        payload['metadata']['gateway_admin_binding_version'] = 1
    write_json_file_atomic(claim.path, payload)
    before = claim.path.read_bytes()

    def unexpected_runtime_db(*args, **kwargs):
        pytest.fail('文件队列恢复不能额外探查旧执行者的 RuntimeDB')

    monkeypatch.setattr(RuntimeRepository, '__init__', unexpected_runtime_db)
    context = _RecoveryContext(time.time() + 100, 3, 1, False, None, None)
    report = recover_gateway_processing_requests_report(paths, params=context)
    assert report.summary['checked'] == 1 and report.summary['failed'] == 0
    if marker in {'ordinary', 'owner_only'}:
        assert report.summary['requeued'] == 1 and report.load_errors == []
        assert not claim.path.exists()
        restored = read_json_file(queued)
        assert restored['id'] == request_id and restored['status'] == 'pending'
        if marker == 'owner_only':
            assert restored['metadata'][REQUEST_OWNER_KEY] == asdict(OwnerIdentity.local_main())
            assert restored['request_fingerprint'] == payload['request_fingerprint']
    else:
        [error] = report.load_errors
        assert error['error_code'] == 'GATEWAY_REVERSE_MIGRATION_UNSUPPORTED'
        assert error['effect_outcome'] == 'not_started'
        assert report.summary['requeued'] == 0 and claim.path.read_bytes() == before
        assert not queued.exists() and not (paths.terminal / queued.name).exists()
