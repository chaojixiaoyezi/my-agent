"""SCALE-FU-01: archived consumed input receipts leave the hot directory; every reader falls back to the archive."""

from unittest.mock import Mock

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import runtime_file_retention as retention
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_loose_layout():
    with kept_files.writable_process_scope(False):
        yield


def _seed(paths, key='input-a'):
    prepared = {'id': key, 'kind': 'ask', 'goal': 'original complete request', 'user_id': 'user-a',
                'conversation': {'channel_conversation_id': 'conversation-a'},
                'metadata': {'client_input_digest': 'digest-' + key, 'channel': 'chat'}}
    row = inputs.GatewayInputReceipt(key, 'digest-' + key, 'message-a', 'consumed', prepared,
                                     inputs._prepared_payload_digest(prepared), 'original-guidance-key', updated_at=1)
    write_json_file_atomic(inputs.gateway_input_receipt_path(paths, key), row.to_dict())
    return row


def _drain(paths):
    reports = []
    for _ in range(100):
        reports.append(retention.archive_terminal_slice(paths, directory='input_receipts', before=100,
                                                        max_entries=1, max_ms=1000))
        if reports[-1]['complete']:
            return reports
    pytest.fail('bounded input retention never completed')


def _prepare(paths, row, prepare=None):
    return inputs.load_or_prepare_gateway_input_locked(
        paths, request_id=row.request_id, client_input_digest=row.client_input_digest,
        client_message_id=row.client_message_id, guidance_dedupe_key=row.guidance_dedupe_key,
        prepared_request=row.prepared_request, prepare_request=prepare)


def test_verified_archive_removes_input_original_and_replay_reuses_archive(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    row = _seed(paths)
    hot = inputs.gateway_input_receipt_path(paths, row.request_id)
    original = hot.read_bytes()
    reports = _drain(paths)
    assert not any(report['errors'] for report in reports)
    assert sum(report['archived_entries'] for report in reports) == 1
    assert not hot.exists()
    assert (paths.root / 'archive/input_receipts/197001/input-a.json').read_bytes() == original
    assert inputs.read_gateway_input_receipt(paths, row.request_id) == row
    prepare = Mock(side_effect=AssertionError('archived input must never be prepared twice'))
    reused, created = _prepare(paths, row, prepare)
    assert reused == row and not created
    prepare.assert_not_called()
    with pytest.raises(ValueError):
        inputs.load_or_prepare_gateway_input_locked(
            paths, request_id=row.request_id, client_input_digest='another input',
            client_message_id=row.client_message_id, guidance_dedupe_key=row.guidance_dedupe_key,
            prepared_request=row.prepared_request)


def test_legacy_retained_original_is_removed_by_the_next_pass(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    row = _seed(paths)
    hot = inputs.gateway_input_receipt_path(paths, row.request_id)
    original = hot.read_bytes()
    _drain(paths)
    if not hot.exists():
        # 旧版本只冷备份不删原件：复原同字节热件模拟存量。
        write_json_file_atomic(hot, row.to_dict())
    assert hot.read_bytes() == original
    reports = _drain(paths)
    assert not any(report['errors'] for report in reports)
    assert not hot.exists()
    assert inputs.read_gateway_input_receipt(paths, row.request_id) == row


def test_publication_failure_keeps_input_original(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    row = _seed(paths)
    hot = inputs.gateway_input_receipt_path(paths, row.request_id)
    original = hot.read_bytes()

    def failed_write(*args, **kwargs):
        raise OSError('injected publication failure')

    monkeypatch.setattr(retention, 'write_bytes_atomic_beneath', failed_write)
    reports = _drain(paths)
    assert any(report['errors'] for report in reports)
    assert hot.read_bytes() == original
    assert inputs.read_gateway_input_receipt(paths, row.request_id) == row


def test_reconciliation_keeps_consumed_disposition_after_archival(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    row = _seed(paths)
    store = Mock(spec_set=[])
    def reconcile():
        return inputs.reconcile_gateway_input_request(
            paths, request_id=row.request_id, conversation_store=store, target_terminal=True)
    assert reconcile() == "consumed"
    _drain(paths)
    assert not inputs.gateway_input_receipt_path(paths, row.request_id).exists()
    assert reconcile() == "consumed"
    assert store.mock_calls == []


def test_admission_matches_archived_original_and_refuses_changed_payload(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    row = _seed(paths)
    _drain(paths)
    hot = inputs.gateway_input_receipt_path(paths, row.request_id)
    assert not hot.exists()
    assert inputs.require_gateway_prepared_identity(paths, row.prepared_request)
    with pytest.raises(ValueError, match="reused with different input"):
        inputs.require_gateway_prepared_identity(paths, {**row.prepared_request, "goal": "changed"})
    assert not inputs.require_gateway_prepared_identity(paths, {**row.prepared_request, "id": "never-archived"})
    assert not hot.exists()
