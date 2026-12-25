"""终态原件删除后仍按封存索引拒绝重放，损坏索引保持终态未知。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import (
    control_service,
    execution_target,
    input_delivery_service,
    queued_steer_expiry,
    recovery,
    request_worker,
    runtime_file_retention,
)
from agent_py_agent.agent.gateway_parts import (
    owner_retention as archive,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file_report, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
from agent_py_agent.agent.gateway_parts.request_binding import GatewayActiveTurnTransition
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture
def sealed(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    key = 'sealed-request'
    original = {
        'id': key, 'kind': 'ask', 'user_id': 'alice', 'prompt': 'hello',
        'status': 'processing', 'turn_phase': 'open',
        'execution_attempt_id': 'attempt-a', 'lease_epoch': 1, 'lease_owner': 'worker-a',
        'lease_heartbeat_at': 1,
        'metadata': {'client_input_digest': 'digest-a'},
        'conversation': {'channel': 'test', 'channel_conversation_id': 'room'},
    }
    response = {'id': key, 'ok': True, 'status': 'done', 'ended_at': 1, 'output': '已完成'}
    canonical = recovery._terminal_gateway_request_payload(key, original, response)
    for folder, body in ((paths.terminal, canonical), (paths.done, canonical), (paths.responses, response)):
        write_json_file_atomic(folder / f'{key}.json', body)
    recovery.mark_gateway_terminal_projection_complete(paths, key, response)
    # 归档发表与热件退役可跨片，实际退役完成后才使用这份 fixture。
    archived = 0
    resume_after = ''
    for _ in range(5):
        result = archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000, resume_after=resume_after)
        assert not result['errors'], result
        archived += result['archived_requests']
        if result['sealed_requests']:
            break
        resume_after = result['resume_after']
    assert archived == result['sealed_requests'] == 1, result
    assert not (paths.terminal / f'{key}.json').exists()
    return SimpleNamespace(paths=paths, key=key, original=original, canonical=canonical, response=response,
                           index=paths.root / 'archive' / 'receipts-index.sqlite3')


def _processing(case, *, status='processing'):
    path = case.paths.processing / f'{case.key}.json'
    write_json_file_atomic(path, dict(case.original, status=status))
    return path


def _corrupt_index(case):
    case.index.write_bytes(b'not a SQLite database')


def test_loose_terminal_short_circuits_without_opening_index(sealed, monkeypatch):
    calls = []
    monkeypatch.setattr(archive, '_receipt_index', lambda *_: calls.append(True))
    write_json_file_atomic(sealed.paths.terminal / f'{sealed.key}.json', sealed.canonical)
    assert archive.gateway_terminal_exists(sealed.paths, f'{sealed.key}.json')
    assert calls == []


def test_sealed_presence_and_absence_use_index_without_reading_body(sealed, monkeypatch):
    original = archive.read_bytes_beneath
    metadata_reads = []
    before = {path: (path.stat().st_size, path.stat().st_mtime_ns)
              for path in sealed.paths.root.rglob('*')}

    def no_segment_read(*args, **kwargs):
        pytest.fail('存在判断不能读取归档段正文')

    def manifest_only(root, relative, **kwargs):
        assert relative == ('archive', 'receipts-manifest.json')
        assert kwargs['max_bytes'] <= 1_048_576
        metadata_reads.append(relative)
        return original(root, relative, **kwargs)

    monkeypatch.setattr(archive, 'lookup_sealed_receipt', no_segment_read)
    monkeypatch.setattr(archive, 'read_bytes_beneath', manifest_only)
    monkeypatch.setattr(archive, 'open_directory_beneath', no_segment_read)
    assert archive.gateway_terminal_exists(sealed.paths, f'{sealed.key}.json')
    assert not archive.gateway_terminal_exists(sealed.paths, 'never-existed.json')
    assert archive.sealed_receipt_exists(sealed.paths, f'requests/terminal/{sealed.key}.json')
    assert metadata_reads == [('archive', 'receipts-manifest.json')]
    assert {path: (path.stat().st_size, path.stat().st_mtime_ns)
            for path in sealed.paths.root.rglob('*')} == before


def test_no_manifest_only_checks_loose_terminal(sealed, monkeypatch):
    (sealed.index.parent / 'receipts-manifest.json').unlink()
    monkeypatch.setattr(archive, '_receipt_index', lambda *_: pytest.fail('无 manifest 不打开索引'))
    assert not archive.gateway_terminal_exists(sealed.paths, f'{sealed.key}.json')
    write_json_file_atomic(sealed.paths.terminal / f'{sealed.key}.json', sealed.canonical)
    assert archive.gateway_terminal_exists(sealed.paths, f'{sealed.key}.json')


@pytest.mark.parametrize('relative', ['', '.', '..', '../escape.json', '/absolute.json'])
def test_invalid_receipt_path_is_rejected_without_index(tmp_path, monkeypatch, relative):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    monkeypatch.setattr(archive, '_receipt_index', lambda *_: pytest.fail('非法路径不能查索引'))
    with pytest.raises(ValueError):
        archive.sealed_receipt_exists(paths, relative)


def test_corrupt_sqlite_is_not_absence(sealed):
    _corrupt_index(sealed)
    with pytest.raises(DataCorruptionError):
        archive.gateway_terminal_exists(sealed.paths, f'{sealed.key}.json')


def test_existing_corruption_error_is_propagated_unchanged(sealed, monkeypatch):
    error = DataCorruptionError('gateway_archive_index_invalid')

    from agent_py_agent.agent.io import readonly_sqlite

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(readonly_sqlite, 'readonly_sqlite_connection', fail)
    with pytest.raises(DataCorruptionError) as caught:
        archive.gateway_terminal_exists(sealed.paths, f'{sealed.key}.json')
    assert caught.value is error


@pytest.mark.parametrize('broken', [False, True])
def test_index_query_is_exact_and_connection_is_closed(sealed, monkeypatch, broken):
    from agent_py_agent.agent.io import readonly_sqlite

    calls, closed = [], []

    def execute(sql, values):
        calls.append((sql, values))
        if broken:
            raise sqlite3.DatabaseError('injected query failure')
        return SimpleNamespace(fetchone=lambda: (1,))

    @contextmanager
    def connection(_path, **options):
        # 封存索引读撞上写者提交时有界原生忙等，不零等待即判忙；没有调用方截止时也不无限等。
        assert options["blocking"] is True and "deadline" not in options
        assert options["timeout"] == runtime_file_retention._ARCHIVE_INDEX_LOCK_WAIT_SECONDS
        try:
            yield SimpleNamespace(execute=execute)
        finally:
            closed.append(True)

    monkeypatch.setattr(readonly_sqlite, 'readonly_sqlite_connection', connection)
    if broken:
        with pytest.raises(DataCorruptionError):
            archive.gateway_terminal_exists(sealed.paths, f'{sealed.key}.json')
    else:
        assert archive.gateway_terminal_exists(sealed.paths, f'{sealed.key}.json')
    assert calls == [('SELECT segment,offset,length,digest FROM receipts WHERE path=?', (f'requests/terminal/{sealed.key}.json',))]
    assert closed == [True]


def test_unified_json_reader_still_reads_sealed_body(sealed):
    report = read_json_file_report(sealed.paths.terminal / f'{sealed.key}.json')
    assert report.load_error is None and report.payload == sealed.canonical
    response = read_json_file_report(sealed.paths.responses / f'{sealed.key}.json')
    assert response.load_error is None and response.payload == sealed.response


def test_receipt_only_projection_uses_verified_archive_version(sealed):
    paths = sealed.paths
    canonical = paths.terminal / f'{sealed.key}.json'
    assert sealed.index.is_file() and not (paths.receipt_archive / 'segments').exists()
    [segment] = paths.receipt_archive.glob('receipts-seg-*.jsonl')
    body = archive.lookup_sealed_receipt(paths, f'requests/terminal/{canonical.name}')
    expected = {'size': len(body), 'mtime_ns': segment.stat().st_mtime_ns}
    assert recovery._required_terminal_stamp(canonical) == expected
    # 新写口启用后，其他键已有新段也不改变本键的来源。
    runtime_file_retention._publish(paths, [('responses', 'other.json', b'{}', 1)],
                                    legacy=False, now=100, period='day', max_bytes=0)
    assert recovery._required_terminal_stamp(canonical) == expected
    assert not canonical.exists()
    assert recovery._terminal_projection_file_stamp(paths.terminal / 'missing.json') == {'size': 0, 'mtime_ns': 0}


def test_new_frame_mismatch_never_uses_intact_older_receipt(sealed, monkeypatch):
    paths = sealed.paths
    canonical = paths.terminal / f'{sealed.key}.json'
    body = archive.lookup_sealed_receipt(paths, f'requests/terminal/{canonical.name}')
    members = [('requests/terminal', canonical.name, body, 123)]
    rows, _ = runtime_file_retention._publish(paths, members, legacy=False, now=100, period='day', max_bytes=0)
    assert recovery._required_terminal_stamp(canonical) == {'size': len(body), 'mtime_ns': 123}
    with pytest.raises(DataCorruptionError, match='segment_stamp_mismatch'):
        runtime_file_retention._verify_publication(paths, [('requests/terminal', canonical.name, body, 124)], rows)
    decode = runtime_file_retention._decode

    def mismatched(frame, **kwargs):
        record, raw = decode(frame, **kwargs)
        return dict(record, original_relpath='requests/terminal/other.json'), raw

    monkeypatch.setattr(runtime_file_retention, '_decode', mismatched)
    with pytest.raises(recovery._TerminalStampUnavailable) as error:
        recovery._required_terminal_stamp(canonical)
    assert isinstance(error.value.__cause__, DataCorruptionError)


@pytest.mark.parametrize('fault', ['generation', 'permission'])
def test_unverified_archive_does_not_supply_a_stamp(sealed, monkeypatch, fault):
    canonical = sealed.paths.terminal / f'{sealed.key}.json'
    if fault == 'generation':
        # 模拟读完记录时正式段名已经换代，已打开的句柄仍能读出完整旧正文。
        monkeypatch.setattr(archive, '_receipt_generation', lambda *_a, **_kw: None)
    else:
        def denied(*_a, **_kw):
            raise PermissionError('synthetic archive unavailable')

        monkeypatch.setattr(runtime_file_retention, 'lookup_gateway_terminal_segment', denied)
    with pytest.raises(recovery._TerminalStampUnavailable) as error:
        recovery._terminal_projection_file_stamp(canonical)
    assert isinstance(error.value.__cause__, DataCorruptionError if fault == 'generation' else PermissionError)
    assert not canonical.exists()


@pytest.mark.parametrize('corrupt', [False, True])
def test_admission_does_not_reuse_terminal_processing(sealed, corrupt):
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    path = _processing(sealed, status='pending')
    pending = sealed.paths.inbox / path.name
    write_json_file_atomic(pending, sealed.original)
    before = path.read_bytes()
    if corrupt:
        _corrupt_index(sealed)
    assert claim_request(sealed.paths, pending) is None
    assert path.read_bytes() == before and pending.exists()


@pytest.mark.parametrize('corrupt', [False, True])
def test_processing_recovery_never_requeues_sealed_request(sealed, corrupt):
    path = _processing(sealed, status='pending')
    before = path.read_bytes()
    if corrupt:
        _corrupt_index(sealed)
    report = recovery.recover_gateway_processing_requests_report(sealed.paths, startup=True)
    assert report.summary['requeued'] == 0
    assert not (sealed.paths.inbox / path.name).exists()
    if corrupt:
        assert report.load_errors and path.read_bytes() == before
    else:
        assert report.summary['archived'] == 1 and not report.load_errors
        assert not path.exists()
        assert read_json_file_report(sealed.paths.terminal / path.name).payload == sealed.canonical


@pytest.mark.parametrize('corrupt', [False, True])
def test_worker_does_not_reopen_capability_closeout(sealed, corrupt):
    # 已封存（或封存未知）的请求在领取时就被拒绝；已领取的在途回合收口只认热终态
    # （include_sealed=False），热终态一出现即不再重开 capability closeout，且不受封存索引损坏打断。
    path = _processing(sealed)
    before = path.read_bytes()
    blocking_modes = []

    def creation_guard(*, blocking=True):
        blocking_modes.append(blocking)
        return nullcontext()

    manager = SimpleNamespace(creation_guard=creation_guard)
    agent = SimpleNamespace(subagents=manager, home_paths=SimpleNamespace(owner_id='local:main'))
    if corrupt:
        _corrupt_index(sealed)
    write_json_file_atomic(sealed.paths.terminal / path.name, sealed.canonical)
    request_worker._close_claimed_parent_capabilities(
        sealed.paths, path, sealed.key, sealed.response, agent, 'attempt-a', 1)
    assert blocking_modes == [False]
    assert path.read_bytes() == before
    assert 'capability_closeout' not in read_json_file_report(path).payload


@pytest.mark.parametrize('corrupt', [False, True])
def test_control_does_not_accept_input_for_sealed_turn(sealed, corrupt):
    path = _processing(sealed)
    record = control_service._GatewayRequestRecord(path, sealed.original)
    scope = control_service.GatewayControlScope('alice', 'test', 'room')
    if corrupt:
        _corrupt_index(sealed)
    assert control_service._load_open_exact_turn(sealed.paths, record, scope, sealed.key) is None


@pytest.mark.parametrize('corrupt', [False, True])
def test_active_turn_cannot_cross_provider_boundary(sealed, corrupt):
    # 已封存（或封存未知）的请求在领取时就被拒绝，不会成为在途原回合（见 test_admission_does_not_reuse_terminal_processing）。
    # 原回合在途时封存方在 T 内核到 processing 就不移走热终态，所以回合转移只认热终态：封存索引损坏/忙不打断已领取的
    # 原回合，热终态一出现即拒绝再次提交模型。
    path = _processing(sealed)
    if corrupt:
        _corrupt_index(sealed)
    transition = GatewayActiveTurnTransition(path, sealed.key, 'attempt-a')
    assert transition('submit', lambda: 'admitted') == 'admitted'
    write_json_file_atomic(sealed.paths.terminal / path.name, sealed.canonical)
    with pytest.raises(InterruptedError):
        transition('submit', lambda: pytest.fail('热终态出现后不能重新提交模型'))


def test_sealer_keeps_hot_terminal_while_original_turn_is_in_flight(sealed):
    # 回合转移只查热终态的前提：同一请求仍在 processing 时，封存切片不得封存并移走它的热终态。
    paths, key = sealed.paths, 'in-flight-request'
    original = dict(sealed.original, id=key)
    response = dict(sealed.response, id=key)
    canonical = recovery._terminal_gateway_request_payload(key, original, response)
    for folder, body in ((paths.terminal, canonical), (paths.done, canonical), (paths.responses, response)):
        write_json_file_atomic(folder / f'{key}.json', body)
    recovery.mark_gateway_terminal_projection_complete(paths, key, response)
    write_json_file_atomic(paths.processing / f'{key}.json', original)
    resume_after = ''
    for _ in range(5):
        result = archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000, resume_after=resume_after)
        assert not result['errors'], result
        resume_after = result['resume_after']
        if not resume_after:
            break
    assert (paths.terminal / f'{key}.json').exists()
    assert not archive.sealed_receipt_exists(paths, f'requests/terminal/{key}.json')


@pytest.mark.parametrize('corrupt', [False, True])
def test_execution_target_does_not_project_sealed_foreground(sealed, corrupt):
    path = _processing(sealed)
    task_id = f'gateway:{sealed.key}'
    write_json_file_atomic(path, dict(sealed.original, conversation_claim={
        'schema_version': 'gateway_conversation_claim.v1', 'request_id': sealed.key,
        'thread_id': 'thread-a', 'task_id': task_id,
    }))
    if corrupt:
        _corrupt_index(sealed)
    assert execution_target._foreground_target(
        sealed.paths, {'task_id': task_id, 'claim_id': 'claim-a'}, 'thread-a') is None


@pytest.mark.parametrize('corrupt', [False, True])
def test_interrupted_queue_move_does_not_restore_terminal_request(sealed, corrupt):
    path = _processing(sealed, status='pending')
    payload = read_json_file_report(path).payload
    before = path.read_bytes()
    context = recovery._RecoveryContext(time.time() + 1000, 3, 10, True, None, None)
    if corrupt:
        _corrupt_index(sealed)
        with pytest.raises(recovery._TerminalConfirmationError) as caught:
            recovery._finish_interrupted_queue_move(sealed.paths, path, payload, context)
        error = caught.value
        assert error.phase == 'canonical_presence'
        assert error.canonical == sealed.paths.terminal / path.name
        assert (error.attempt_id, error.lease_epoch) == (payload['execution_attempt_id'], payload['lease_epoch'])
        assert isinstance(error.source, DataCorruptionError)
        assert error.__cause__ is error.source
        assert str(error.source).startswith('GATEWAY_ARCHIVE_INDEX_CORRUPT:')
        assert error.diagnostic()['terminal_published'] is None
    else:
        with pytest.raises(DataCorruptionError, match='interrupted queue move conflicts with pending or terminal request'):
            recovery._finish_interrupted_queue_move(sealed.paths, path, payload, context)
    assert path.read_bytes() == before
    assert not (sealed.paths.inbox / path.name).exists()


@pytest.mark.parametrize('corrupt', [False, True])
def test_current_requeue_does_not_restore_terminal_request(sealed, corrupt):
    path = _processing(sealed)
    claim = GatewayClaim(path, sealed.key, 'attempt-a', 1, 'worker-a')
    if corrupt:
        _corrupt_index(sealed)
    with pytest.raises(DataCorruptionError):
        recovery._requeue_current_processing_locked(sealed.paths, claim, time.time() + 100)
    assert path.exists() and not (sealed.paths.inbox / path.name).exists()


@pytest.mark.parametrize('corrupt', [False, True])
def test_terminal_commit_preserves_existing_sealed_outcome(sealed, corrupt):
    path = _processing(sealed)
    conflict = recovery._terminal_gateway_request_payload(
        sealed.key, sealed.original, dict(sealed.response, output='另一个结果'))
    if corrupt:
        _corrupt_index(sealed)
    with pytest.raises((DataCorruptionError, RuntimeError)):
        recovery._commit_gateway_terminal_request(sealed.paths, path, sealed.paths.done, sealed.key, conflict)
    assert path.exists() and not (sealed.paths.terminal / path.name).exists()


@pytest.mark.parametrize('corrupt', [False, True])
def test_input_lifecycle_keeps_sealed_terminal_authority(sealed, corrupt):
    _processing(sealed)
    if corrupt:
        _corrupt_index(sealed)
    assert input_delivery_service._gateway_turn_lifecycle_locked(sealed.paths, sealed.key) == (
        'unknown' if corrupt else 'terminal')


def test_input_terminal_without_hot_propagates_corruption(sealed):
    assert input_delivery_service._terminal_request_without_hot(sealed.paths, sealed.key)
    _corrupt_index(sealed)
    with pytest.raises(DataCorruptionError):
        input_delivery_service._terminal_request_without_hot(sealed.paths, sealed.key)


def test_expired_steer_blocks_when_terminal_index_is_unknown(sealed):
    _corrupt_index(sealed)
    assert queued_steer_expiry.resume_expired_steer(
        sealed.paths, sealed.paths.inbox / f'{sealed.key}.json') == 'blocked'


@pytest.mark.parametrize('corrupt', [False, True])
def test_dispatch_preserves_sealed_authority_and_never_resubmits(sealed, corrupt):
    path = sealed.paths.inbox / f'{sealed.key}.json'
    pending = dict(sealed.original, status='pending')
    pending.pop('execution_attempt_id')
    write_json_file_atomic(path, pending)
    before = path.read_bytes()
    if corrupt:
        _corrupt_index(sealed)
    submissions = []
    limits = request_worker.AdmissionLimits(user_inflight=1, global_inflight=1)
    assert not request_worker.dispatch_pending_requests(sealed.paths, limits, lambda *args: submissions.append(args))
    assert not submissions
    if corrupt:
        assert path.read_bytes() == before
    else:
        assert not path.exists()
        archived = read_json_file_report(sealed.paths.done / path.name)
        assert not archived.load_error and archived.payload == sealed.canonical


def test_recovery_failure_observes_sealed_terminal_without_losing_original_error(sealed):
    path = _processing(sealed)
    action, report = recovery._recovery_failure_observation(
        sealed.paths, path, sealed.original, OSError('injected projection failure'))
    assert action == 'archived' and report['terminal_committed']
    assert report['error_type'] == 'OSError'


@pytest.mark.parametrize('corrupt', [False, True])
def test_control_receipt_lifecycle_prefers_sealed_terminal(sealed, corrupt):
    _processing(sealed)
    if corrupt:
        _corrupt_index(sealed)
    scope = control_service.GatewayControlScope('alice', 'test', 'room')
    assert control_service._exact_gateway_turn_lifecycle_locked(sealed.paths, scope, sealed.key) == (
        'unknown' if corrupt else 'terminal')


@pytest.mark.parametrize('corrupt', [False, True])
def test_input_materialization_does_not_recreate_sealed_request(sealed, corrupt):
    receipt = input_delivery_service.GatewayInputReceipt(
        request_id=sealed.key, client_input_digest='digest-a', client_message_id=sealed.key,
        state='queued', prepared_request=sealed.original,
        prepared_payload_digest=input_delivery_service._prepared_payload_digest(sealed.original),
        guidance_dedupe_key=sealed.key,
    )
    if corrupt:
        _corrupt_index(sealed)
        with pytest.raises(DataCorruptionError):
            input_delivery_service._materialize_prepared_request_locked(sealed.paths, receipt)
    else:
        assert not input_delivery_service._materialize_prepared_request_locked(sealed.paths, receipt)
    assert not (sealed.paths.inbox / f'{sealed.key}.json').exists()
