import errno
import json
import os
import shutil

import pytest

from agent_py_agent.agent.business_spaces.v13_store import V13Store
from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.common.directory_lock import locked_private_directory
from agent_py_agent.agent.gateway_parts import business_artifacts_http as media
from agent_py_agent.agent.gateway_parts import business_upload_registry as uploads
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_quota_payload
from agent_py_agent.tests.test_mega_business_api_actions import native_http as native_http
from agent_py_agent.tests.test_mega_business_api_actions import native_request
from agent_py_agent.tests.test_nw37_r3_v13_compensation_and_archive import r3_native as r3_native
from agent_py_agent.tests.test_rework_r5_media_registry_atomicity import _download, _seed, _upload


def _create_space(http):
    status, _, raw = native_request(http, 'POST', '/client/business', {
        'action': 'spaces.create', 'request_id': 'a01-space-create',
        'params': {'name': '产物分段核验'}, 'idempotency_key': 'a01-create-space-key',
    })
    assert status == 200, raw
    services, = http[0]._business_services.values()
    home = services.owner_home
    (home / 'quota.json').write_text(json.dumps(default_quota_payload()), encoding='utf-8')
    return json.loads(raw)['data']['space_id'], services


def test_cold_upload_refuses_before_blob_and_warm_upload_leaves_legacy_untouched(native_http, monkeypatch):
    sid, services = _create_space(native_http)
    home = services.owner_home
    legacy = home.joinpath(*uploads._SOURCE)
    legacy.parent.mkdir(parents=True)
    with legacy.open('w', encoding='utf-8') as handle:
        for index in range(720):
            handle.write(json.dumps({'artifact_id': f'legacy-{index}', 'metadata': {'history': 'a' * 1024}}) + '\n')
    before = legacy.stat()
    assert before.st_size > media._UPLOAD_PRECHECK_BYTES

    status, response = _upload(native_http, sid, 'a01-cold-upload-key', b'new data')
    assert (status, response['error']['code'], response['effect_outcome']) == (503, 'HOST_NOT_READY', 'not_started')
    assert 'offset=' in response['error']['message']
    assert not list(home.joinpath(*uploads._ROOT).glob('*.blob'))
    assert not home.joinpath(*uploads._HEAD).exists()

    status, first = _upload(native_http, sid, 'a01-cold-upload-key', b'new data')
    assert status == 201, first
    real_read = uploads._read
    legacy_reads = []

    def observe_legacy(fd, offset, count):
        if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) == (before.st_dev, before.st_ino):
            legacy_reads.append((offset, count))
        return real_read(fd, offset, count)

    monkeypatch.setattr(uploads, '_read', observe_legacy)
    for index in range(5):
        status, later = _upload(native_http, sid, f'a01-warm-upload-{index:02}', b'another')
        assert status == 201, later
    assert _upload(native_http, sid, 'a01-cold-upload-key', b'new data') == (201, first)
    after = legacy.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    assert legacy_reads == []
    assert _download(native_http, first)[::2] == (200, b'new data')


def test_uncommitted_tail_segment_remains_invisible_and_next_id_can_publish(native_http, monkeypatch):
    sid, services, head, first, data = _seed(native_http)
    before = head.read_bytes()
    head_value = json.loads(before)
    segment = services.owner_home.joinpath(*uploads._segment_parts(head_value['end']))
    original_rename = nofollow_fs.os.rename
    failures = []

    def fail_head(source, target, *args, **kwargs):
        if target == head.name and not failures:
            assert segment.is_file()
            failures.append(target)
            raise OSError(errno.EIO, 'injected head rename failure')
        return original_rename(source, target, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(nofollow_fs.os, 'rename', fail_head)
        status, refused = _upload(native_http, sid, 'a01-orphan-upload-key', b'pending')
    assert failures and (status, refused['error']['code']) == (503, 'OUTCOME_UNKNOWN')
    assert head.read_bytes() == before
    assert _download(native_http, first)[::2] == (200, data)
    assert _upload(native_http, sid, 'a01-orphan-upload-key', b'pending')[1]['error']['code'] == 'OUTCOME_UNKNOWN'
    status, later = _upload(native_http, sid, 'a01-independent-upload', b'published')
    assert status == 201, later
    assert _download(native_http, later)[::2] == (200, b'published')


def test_cross_segment_pagination_and_exact_non_tail_compensation(r3_native):
    sid, services, head, first, _ = _seed(r3_native)
    status, second = _upload(r3_native, sid, 'a01-second-upload-key', b'second')
    assert status == 201, second
    status, third = _upload(r3_native, sid, 'a01-third-upload-key', b'third')
    assert status == 201, third

    def pages():
        ids = []
        cursor = None
        for index in range(10):
            params = {'filter': {'space_id': sid}, 'limit': 1}
            if cursor is not None:
                params['cursor'] = cursor
            status, _, raw = native_request(r3_native, 'POST', '/client/business', {
                'action': 'artifacts.list', 'request_id': f'a01-artifacts-page-{index}', 'params': params,
            })
            assert status == 200, json.loads(raw)
            page = json.loads(raw)['data']
            ids.extend(item['artifact_id'] for item in page['items'])
            cursor = page['next_cursor']
            if cursor is None:
                return ids
        raise AssertionError('分页未到终点')

    assert pages() == [item['artifact_id'] for item in (first, second, third)]
    before = json.loads(head.read_bytes())['end']
    media.retract_uncommitted_upload(services.owner_home, services.owner_id,
        second['artifact_id'], second['content_sha256'])
    assert json.loads(head.read_bytes())['end'] > before
    assert pages() == [first['artifact_id'], third['artifact_id']]
    assert _download(r3_native, second)[0] == 404
    assert _download(r3_native, third)[::2] == (200, b'third')
    status, replay = _upload(r3_native, sid, 'a01-second-upload-key', b'replacement')
    assert status == 201 and replay['artifact_id'] == second['artifact_id']
    assert replay['version_ref'] != second['version_ref']
    assert _download(r3_native, replay)[::2] == (200, b'replacement')


def test_mixed_backup_can_restore_to_new_inode_and_reject_edited_legacy(native_http, tmp_path):
    sid, services = _create_space(native_http)
    home = services.owner_home
    legacy = home.joinpath(*uploads._SOURCE)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b'{"artifact_id":"legacy-a","metadata":{}}\n')
    status, uploaded = _upload(native_http, sid, 'a01-mixed-restore-key', b'restore')
    assert status == 201, uploaded
    initial = uploads.lookup_business_upload(home, uploaded['artifact_id'])
    assert initial.record is not None
    initial_inode = legacy.stat().st_ino
    business_root = home.joinpath(*uploads._ROOT)
    backup = tmp_path / 'backup'
    shutil.copytree(business_root, backup)
    business_root.rename(business_root.with_name('business-before-restore'))
    shutil.copytree(backup, business_root)
    assert legacy.stat().st_ino != initial_inode
    result = uploads.lookup_business_upload(home, uploaded['artifact_id'])
    assert result.record == initial.record
    assert uploads.lookup_business_upload(home, 'legacy-a').record is not None
    assert _download(native_http, uploaded)[::2] == (200, b'restore')
    legacy.write_bytes(legacy.read_bytes().replace(b'legacy-a', b'legacy-z'))
    with pytest.raises(HostAPIError, match='legacy_content_changed'):
        uploads.lookup_business_upload(home, 'another-id')


def test_active_directory_removal_and_exact_segment_edits_fail_closed(native_http):
    sid, services, _, first, _ = _seed(native_http)
    home = services.owner_home
    status, second = _upload(native_http, sid, 'a01-proof-second-key', b'second')
    assert status == 201, second
    verified = uploads.lookup_business_upload(home, first['artifact_id'])
    target = home.joinpath(*uploads._segment_parts(verified.proof.offset))
    original = target.read_bytes()
    target.write_bytes(original.replace(b'original.txt', b'replaced.txt'))
    with pytest.raises(HostAPIError, match='STATE_CONFLICT'):
        uploads.verify_record_proof(home, verified.proof)
    target.write_bytes(original)
    assert uploads.lookup_business_upload(home, first['artifact_id']).record is not None
    target.unlink()
    status, response = _upload(native_http, sid, 'a01-after-loss-key', b'must remain invisible')
    assert (status, response['error']['code'], response['effect_outcome']) == (503, 'STORE_UNAVAILABLE', 'not_started')
    assert len(list(home.joinpath(*uploads._ROOT).glob('*.blob'))) == 2


def test_warm_reader_budget_does_not_charge_or_read_publication_tail(native_http, monkeypatch):
    _, services, _, uploaded, _ = _seed(native_http)
    home = services.owner_home
    current = uploads.lookup_business_upload(home, uploaded['artifact_id'])
    inode = home.joinpath(*uploads._segment_parts(current.proof.offset)).stat().st_ino
    old_read = uploads._read
    reads = []

    def observe(fd, offset, count):
        if os.fstat(fd).st_ino == inode:
            reads.append(count)
        return old_read(fd, offset, count)

    monkeypatch.setattr(uploads, '_read', observe)
    with locked_private_directory(home, relative_parts=uploads._ROOT, lock_name='.business-artifacts.lock'):
        result = uploads.lookup_business_upload(home, 'unrelated', writer_locked=True, max_total_bytes=1)
    assert result.record is None and not result.pending
    assert reads == []


def test_compensation_can_resume_when_registry_commit_fails_after_blob_unlink(native_http, monkeypatch):
    sid, services, head, uploaded, _ = _seed(native_http)
    home = services.owner_home
    blob = home.joinpath(*uploads._ROOT, uploaded['artifact_id'] + '.blob')
    original_rename = nofollow_fs.os.rename

    def fail_head(source, target, *args, **kwargs):
        if target == head.name:
            assert not blob.exists()
            raise OSError(errno.EIO, 'injected retirement rename failure')
        return original_rename(source, target, *args, **kwargs)

    def compensate():
        media.retract_uncommitted_upload(home, services.owner_id, uploaded['artifact_id'], uploaded['content_sha256'])

    with monkeypatch.context() as failure:
        failure.setattr(nofollow_fs.os, 'rename', fail_head)
        with pytest.raises(OSError, match='retirement rename'):
            compensate()
    assert not blob.exists()
    assert uploads.lookup_business_upload(home, uploaded['artifact_id']).record is not None
    compensate()
    assert uploads.lookup_business_upload(home, uploaded['artifact_id']).record is None
    status, replay = _upload(native_http, sid, 'r2-seed-upload-key', b'retried')
    assert status == 201 and replay['artifact_id'] == uploaded['artifact_id']


def test_v13_first_store_lock_directory_is_accounted_with_incomplete_quota_scan(tmp_path, monkeypatch):
    home = tmp_path / 'owner'
    (home / 'data').mkdir(parents=True)
    (home / 'data' / 'seed').write_bytes(b'existing owner data')
    (home / 'quota.json').write_text(json.dumps({'max_disk_mb': 10}), encoding='utf-8')
    owner_quota.reconcile_owner_quota_slice(home, max_entries=1000, max_ms=5000)
    assert not (home / 'data' / 'business_v13').exists()
    monkeypatch.setattr(owner_quota, '_bounded_quota_snapshot', lambda *_args, **_kwargs: (0, 0, False))
    store = V13Store(home, owner_id='local/test')
    result = store.transaction('first_store', lambda _records: {'ok': True},
        idempotency_key='a01-first-store-key', params_digest='first-transaction')
    assert result == {'ok': True}
    assert store.revision('first_store') == 1
    after = owner_quota._read_quota_ledger(home)
    assert after['dirty_since'] is None and not after['reservations']
