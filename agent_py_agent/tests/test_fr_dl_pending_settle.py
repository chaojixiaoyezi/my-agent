"""Host settlements use only a physical spool, synthetic component evidence and a local recorder."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    PendingGatewayReply,
    deliver_host_envelope,
)
from agent_py_agent.agent.adapter.manager import _gateway_delivery_key
from agent_py_agent.agent.delivery import (
    ChannelAdapterRegistry,
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
)
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    resolve_storage_lane,
)
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists, kept_mtime_ns

REJECTED = 'DELIVERY_RECIPIENT_REJECTED'
EXPIRED = 'DELIVERY_OUTCOME_UNKNOWN_EXPIRED'
HOUR = 3600
DAY = 24 * HOUR
ENVELOPE = ReplyEnvelope('fixture')
DIGEST = hashlib.sha256(json.dumps({
    'content': ENVELOPE.content, 'format': ENVELOPE.format, 'attachments': [],
    'evidence_refs': ENVELOPE.evidence_refs}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def example(key, now, *, age=26 * HOUR, phase='unknown', code=None, target='ou_fixture'):
    stable = 'host-delivery:' + key
    component = {'component_id': 'text:0', 'message_key': 'synthetic-' + key,
                 'first_dispatch_at': now - age, 'phase': phase,
                 'effect_outcome': 'not_started' if phase == 'recipient_rejected' else 'unknown',
                 'provider_code': code, 'provider_message_id': None, 'upload_ref': None,
                 'payload_sha256': hashlib.sha256(b'fixture').hexdigest()}
    return PendingGatewayReply(stable, 'feishu', target, '', watch_kind='host_delivery',
        progress_draft={'host_payload_sha256': DIGEST}, created_at=now - age - 2,
        delivery_attempts=1, next_delivery_at=now - age + 1, claim_epoch=1,
        dispatch={'state': 'retryable', 'retry_reason': 'provider_idempotent', 'owner': 'fixture-worker',
                  'claim_epoch': 1, 'message_sequence': 'final', 'next_cursor': 0,
                  'payload_sha256': DIGEST, 'started_at': now - age, 'completed_at': now - age + 0.1,
                  'first_dispatch_at': now - age, 'message_key': _gateway_delivery_key(
                      message_id='', request_id=stable, phase='final'), 'component_receipts': [component]})


def fixture(home, kind):
    owner = 'local/main' if kind != 'feishu' else 'providers/feishu/users/ou_fixture'
    path = home / 'owners' / owner
    root = (home / 'gateway' if kind == 'shared' else path / 'data') / 'channel-delivery'
    return SimpleNamespace(kind=kind, root=root, store=GatewayReplyDeliveryStore(root),
        home=SimpleNamespace(owner_home_dir=path, owner_data_dir=path / 'data', owner_id=owner),
        cursor={}, calls=[])


def tick(case, now, *, limit=64):
    if case.kind == 'shared':
        worker = GatewayReplyDeliveryWorker(case.store, poll_response=lambda _: None,
            deliver_response=lambda *args: case.calls.append('send') or True)
        worker.run_once()
        return
    lane = resolve_storage_lane('outbox_delivery')
    if lane is None:  # Before this family was bound, the coordinator only preserved the directory.
        return
    receipt = lane(StorageLaneRequest('outbox_delivery', case.home, now, case.cursor,
        StorageLaneBudget(limit, 8 * 1024 * 1024, time.monotonic() + .025), False, False, None, None))
    assert 0 <= receipt['items'] <= limit
    case.cursor = receipt['cursor']


def reenter(case, key, monkeypatch):
    from agent_py_agent.agent.gateway_parts import daemon_metadata

    # A regression is allowed to reach the recorder, not probe the workstation for its lease identity.
    monkeypatch.setattr(daemon_metadata, 'build_process_identity', lambda: {
        'host_id': 'fixture-only', 'pid': 466, 'start_time': 'synthetic'})
    registry = ChannelAdapterRegistry()
    recorder = SimpleNamespace(provider_idempotent_delivery=True, provider_idempotency_window_seconds=3600,
        send_message=lambda *_: case.calls.append('send') or True)
    registry.register_adapter('feishu', recorder)
    return deliver_host_envelope(DeliveryService(registry), GatewayReplyDeliveryStore(case.root),
        DeliveryContext('feishu', 'ou_fixture', mode='proactive', idempotency_key=key), ENVELOPE,
        send_prepared=lambda: case.calls.append('send') or SimpleNamespace(delivery_status='sent'))


@pytest.mark.parametrize('kind', ('local', 'feishu', 'shared'))
def test_settle_both_reasons_original_key_never_calls_sender_and_reclaim_only_after_seven_days(tmp_path, monkeypatch, kind):
    now = time.time()
    clock = [now]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    case = fixture(tmp_path, kind)
    rows = [example('expired', now), example('rejected', now, age=1, phase='recipient_rejected', code=99992351)]
    reasons = [EXPIRED, REJECTED]
    for row in rows:
        case.store.put_if_absent(row)
    for _ in range(12):
        tick(case, clock[0])
    for row, reason in zip(rows, reasons, strict=True):
        receipt = case.store.terminal_receipt(row.stable_id)
        assert receipt and receipt['disposition'] == 'discarded' and receipt['reason'] == reason
        assert receipt['reason_message'] and receipt['sent_at'] == now
        assert receipt['component_receipts'] == row.dispatch['component_receipts']
        assert not kept_exists(case.store._pending_path(row.stable_id))
        assert reenter(case, row.stable_id.removeprefix('host-delivery:'), monkeypatch).delivery_status == 'unknown'
    assert case.calls == []
    clock[0] += 7 * DAY - 1
    for _ in range(10):
        tick(case, clock[0])
    assert all(case.store.terminal_receipt(row.stable_id) for row in rows)
    clock[0] += DAY + 2
    for _ in range(20):
        tick(case, clock[0])
    for row in rows:
        assert case.store.terminal_receipt(row.stable_id) is None
        assert not case.store._pending_path(row.stable_id).with_suffix('.json.lock').exists()
    assert case.calls == []


@pytest.mark.parametrize('case_id', (
    'inside_grace', 'at_threshold', 'claim_expired', 'dispatch_in_flight', 'retryable', 'cleanup',
    'non_host', 'other_provider', 'wrong_target_code', 'unknown_rejection', 'string_code',
    'missing_clock', 'different_clock', 'component_inflight', 'prior_confirmed', 'provider_message',
    'upload_ref', 'changed_digest', 'missing_component_key', 'different_epoch', 'ambiguous_retry',
    'other_recipient_kind', 'chat_create_reject', 'reply_route', 'different_physical_recipient',
))
def test_protects_unchanged_pending_bytes_and_original_claim(tmp_path, case_id):
    now = time.time()
    case = fixture(tmp_path, 'local')
    row = example(case_id, now)
    fact = dict(row.dispatch['component_receipts'][0])
    marker = {**row.dispatch, 'component_receipts': [fact]}
    changes = {}
    if case_id in ('inside_grace', 'at_threshold'):
        fact['first_dispatch_at'] = marker['first_dispatch_at'] = now - (24 if case_id == 'inside_grace' else 25) * HOUR
    elif case_id == 'claim_expired':
        changes.update(claim_owner='existing-worker', claim_expires_at=now-1)
    elif case_id == 'dispatch_in_flight':
        marker['state'] = 'dispatch-started'
    elif case_id == 'retryable':
        fact.update(phase='retryable_failed', effect_outcome='not_started', provider_code=500)
        fact['first_dispatch_at'] = marker['first_dispatch_at'] = now - 10
    elif case_id == 'cleanup':
        changes['progress_draft'] = {**row.progress_draft, 'render_kind': 'card', 'message_id': 'om_card'}
    elif case_id == 'non_host':
        changes['watch_kind'] = 'request_result'
    elif case_id == 'other_provider':
        changes['channel'] = 'fixture-provider'
    elif case_id in ('wrong_target_code', 'unknown_rejection', 'string_code'):
        code = {'wrong_target_code': 99992351, 'unknown_rejection': 555123456, 'string_code': '99992351'}[case_id]
        fact.update(phase='recipient_rejected', effect_outcome='not_started', provider_code=code)
        if case_id == 'wrong_target_code':
            changes['user_id'] = 'oc_room'
    elif case_id == 'missing_clock':
        fact['first_dispatch_at'] = None
    elif case_id == 'different_clock':
        fact['first_dispatch_at'] = now - 10
    elif case_id in ('component_inflight', 'prior_confirmed'):
        phase = 'send_started' if case_id == 'component_inflight' else 'send_confirmed'
        marker['component_receipts'].insert(0, {**fact, 'phase': phase, 'component_id': 'text:prior',
            'provider_message_id': 'om_prior' if phase == 'send_confirmed' else None})
    elif case_id == 'provider_message':
        fact['provider_message_id'] = 'om_proof'
    elif case_id == 'upload_ref':
        fact['upload_ref'] = 'upload-ref'
    elif case_id == 'changed_digest':
        marker['payload_sha256'] = '0' * 64
    elif case_id == 'missing_component_key':
        fact['message_key'] = ''
    elif case_id == 'different_epoch':
        changes['claim_epoch'] = 2
    elif case_id == 'ambiguous_retry':
        marker['retry_reason'] = 'not_started'
    elif case_id in ('other_recipient_kind', 'chat_create_reject'):
        changes['user_id'] = 'oc_room'
        if case_id == 'chat_create_reject':
            fact.update(phase='recipient_rejected', effect_outcome='not_started', provider_code=230013)
    elif case_id == 'reply_route':
        changes['message_id'] = 'om_original'
    elif case_id == 'different_physical_recipient':
        changes['channel_chat_type'] = 'group'
    row = replace(row, dispatch=marker, **changes)
    case.store.put_if_absent(row)
    path = case.store._pending_path(row.stable_id)
    before = kept_bytes(path)
    for _ in range(4):
        tick(case, now)
    assert kept_bytes(path) == before
    assert not case.store.was_sent(row.stable_id)


def test_prior_sent_proof_is_not_reclassified(tmp_path):
    now = time.time()
    case = fixture(tmp_path, 'local')
    row = example('prior', now)
    case.store.put_if_absent(row)
    case.store.mark_sent(row)
    before = kept_bytes(case.store._sent_path(row.stable_id))
    for _ in range(4):
        tick(case, now)
    assert kept_bytes(case.store._sent_path(row.stable_id)) == before
    assert case.store.terminal_receipt(row.stable_id)['disposition'] == 'sent'


def test_fresh_explicit_reentry_does_not_race_rejection_into_a_new_send(tmp_path, monkeypatch):
    now = time.time()
    case = fixture(tmp_path, 'local')
    row = example('rejected', now, age=1, phase='recipient_rejected', code=99992351)
    case.store.put_if_absent(row)
    assert reenter(case, 'rejected', monkeypatch).delivery_status == 'unknown'
    assert case.calls == []
    assert case.store.terminal_receipt(row.stable_id)['reason'] == REJECTED


def test_serialized_owner_cursor_resumes_bounded_pages_and_then_sleeps(tmp_path):
    now = time.time()
    case = fixture(tmp_path, 'feishu')
    rows = [example(str(i), now) for i in range(20)]
    for row in rows:
        case.store.put_if_absent(row)
    tick(case, now, limit=3)
    assert len(case.store.pending()) >= len(rows) - 3
    case.store.close()
    kept_files.close_connections(case.home.owner_home_dir, scope='user')
    case.store = GatewayReplyDeliveryStore(case.root)
    case.cursor = json.loads(json.dumps(case.cursor))
    for _ in range(90):
        tick(case, now + 1, limit=3)
    assert not case.store.pending()
    assert all(case.store.terminal_receipt(row.stable_id)['reason'] == EXPIRED for row in rows)
    prior = dict(case.cursor)
    tick(case, now + 20, limit=3)
    assert case.cursor == prior


def test_receipt_written_before_interruption_is_resumed_without_rewriting_it(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter import host_delivery_settlement as settlement

    now = time.time()
    case = fixture(tmp_path, 'local')
    row = example('interrupted', now)
    original = settlement._matching_receipt
    failed = [False]

    def interrupted(root, name, receipt, meter):
        observed = original(root, name, receipt, meter)
        if observed == 'same' and not failed[0]:
            failed[0] = True
            raise OSError('synthetic interruption after receipt publication')
        return observed

    # 老进程在回执落盘、移除待发之前中断；第一次打开新库时两份旧文件必须都还在。
    kept_files.close_connections(case.home.owner_home_dir, scope='user')
    with kept_files.writable_process_scope(False):
        case.store.put_if_absent(row)
        monkeypatch.setattr(settlement, '_matching_receipt', interrupted)
        for _ in range(8):
            tick(case, now)
            if failed[0]:
                break
        assert failed[0]
        path = case.store._sent_path(row.stable_id)
        proof = path.read_bytes(), path.stat().st_mtime_ns
        assert case.store._pending_path(row.stable_id).is_file()
    discard_budgeted_writer(case.root / 'pending.sqlite3')
    case.store.close()
    case.store = GatewayReplyDeliveryStore(case.root)
    case.cursor = {}  # previous tick did not publish its cursor at the simulated restart
    for _ in range(9):
        tick(case, now + 5)
    assert not kept_exists(case.store._pending_path(row.stable_id))
    assert (kept_bytes(path), kept_mtime_ns(path)) == proof
    assert case.cursor['by_reason'] == {REJECTED: 0, EXPIRED: 1}


def test_shared_restart_keeps_typed_totals_in_original_cursor_not_another_file(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter.delivery import read_shared_host_discard_summary

    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    case = fixture(tmp_path, 'shared')
    for i in range(4):
        case.store.put_if_absent(example(str(i), now, phase='recipient_rejected', code=99992351))
    for _ in range(24):
        case.store = GatewayReplyDeliveryStore(case.root)
        tick(case, now)
    assert read_shared_host_discard_summary(case.root / 'pending.sqlite3') == {
        'state': 'last_complete_sweep', 'as_of': now, 'by_reason': {REJECTED: 4, EXPIRED: 0}}
    assert (case.root.parent / 'gateway_state.sqlite3').is_file()
    assert all(p.name in {'pending', 'sent'} for p in case.root.glob('*'))
    assert not case.calls


def test_projection_uncertainty_keeps_the_same_pending_record(tmp_path):
    now = time.time()
    case = fixture(tmp_path, 'local')
    row = example('not_yet_indexed', now)
    pending = case.store._pending_path(row.stable_id)
    case.store.put_if_absent(row)
    before = kept_bytes(pending)
    with kept_files.transaction(case.home.owner_home_dir, scope='user') as db:
        db.execute('DELETE FROM ch_delivery_pending WHERE key=?', (pending.stem,))
    for _ in range(8):
        tick(case, now)
    assert kept_bytes(pending) == before and not case.store.was_sent(row.stable_id)


def test_records_from_before_the_update_are_settled_without_another_message(tmp_path):
    """旧小库里没结清的标记只说明那份索引可能过时；接进库时按原件重建了索引，就照常了结，这个人不用再发一次主动消息。"""
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
        private_projection_connection,
    )

    now = time.time()
    case = fixture(tmp_path, 'local')
    rows = [example(str(i), now) for i in range(3)]
    kept_files.close_connections(case.home.owner_home_dir, scope='user')
    with kept_files.writable_process_scope(False):
        for row in rows:
            case.store.put_if_absent(row)
        with private_projection_connection(case.root / 'pending.sqlite3') as db:
            db.execute('INSERT INTO intents VALUES (?)', (case.store._pending_path(rows[0].stable_id).stem,))
    discard_budgeted_writer(case.root / 'pending.sqlite3')
    for _ in range(8):
        tick(case, now)
    assert not any(kept_exists(case.store._pending_path(row.stable_id)) for row in rows)
    assert case.cursor['by_reason'] == {REJECTED: 0, EXPIRED: 3} and not case.calls


def test_transient_busy_is_rechecked_on_the_existing_minute_tick(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter import host_delivery_settlement as settlement

    now = time.time()
    case = fixture(tmp_path, 'local')
    row = example('once-busy', now)
    case.store.put_if_absent(row)
    native = settlement._settle_one_kept

    def busy(*args, **kwargs):
        raise BlockingIOError('fixture: one busy sweep')

    monkeypatch.setattr(settlement, '_settle_one_kept', busy)
    for _ in range(6):
        tick(case, now)
    assert kept_exists(case.store._pending_path(row.stable_id))
    assert case.cursor['next_audit_at'] == now + 60
    monkeypatch.setattr(settlement, '_settle_one_kept', native)
    for _ in range(6):
        tick(case, now + 61)
    assert case.store.terminal_receipt(row.stable_id)['reason'] == EXPIRED


def test_owner_status_formats_only_published_census_and_separates_shared(tmp_path):
    from agent_py_agent.agent.user_space.owner_maintenance import _publish_marker
    from agent_py_agent.cli.local_delivery_status import (
        format_host_discard_status,
        host_discard_status,
    )

    now = time.time()
    case = fixture(tmp_path, 'feishu')
    case.store.put_if_absent(example('diagnostic', now))
    for _ in range(8):
        tick(case, now)
    marker = case.home.owner_data_dir / 'maintenance.json'
    _publish_marker(marker, {'storage_maintenance': {'cursors': {'outbox_delivery': case.cursor}}}, (0, 0))
    case.home.root = tmp_path
    summary = host_discard_status(SimpleNamespace(home_paths=case.home), tmp_path / 'gateway')
    assert summary == {'owner': {'state': 'last_complete_sweep', 'as_of': now,
                                  'by_reason': {REJECTED: 0, EXPIRED: 1}}}
    assert EXPIRED + '=1' in format_host_discard_status(summary)[0]
    assert not (tmp_path / 'gateway').exists()
