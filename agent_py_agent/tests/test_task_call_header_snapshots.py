"""任务头节流的行为回归，真实数据压测由独立验收覆盖。"""

import json
import os
import shutil
import sqlite3
import time
from contextlib import closing
from dataclasses import replace

import pytest

from agent_py_agent.agent.local_storage.owner_read_index import _OWNER_INDEX_MAX_ROW_BYTES
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.observability import task_call_retention as packed
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.observability.telemetry_ledger import _encode
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

OWNERS = ('local/main', 'providers/feishu/users/ou_header_snapshots')
TASK = 'header-snapshots'
START = 1_800_000_000


def _segment_frames(directory):
    for path in sorted(directory.glob('*.jsonl')):
        with path.open('rb') as stream:
            for line in stream:
                yield packed._decode_frame(line)


def _header_count(directory):
    return sum(frame['original_relpath'].endswith(f'/{TASK}.json') for frame, _ in _segment_frames(directory))


def _round(sequence):
    return dict(round_id=f'round-{sequence}', started_at=START + sequence, prompt_tokens=sequence, duration_ms=10)


def _interrupt_rollback_before_task_head(owner, monkeypatch):
    legacy = owner.joinpath(*packed._LEGACY)
    head = legacy / f'{TASK}.json'
    sidecar = legacy / f'{TASK}.rounds.jsonl'
    install_image = packed._install_image

    def interrupt_before_head(home, name, chunks, updated, expected_size=None):
        if name == head.name:
            assert sidecar.is_file() and not head.exists()
            raise RuntimeError('interrupted before publishing the legacy head')
        return install_image(home, name, chunks, updated, expected_size)

    with monkeypatch.context() as patch:
        patch.setattr(packed, '_install_image', interrupt_before_head)
        with pytest.raises(RuntimeError, match='interrupted before publishing the legacy head'):
            packed.unpack_segments_to_legacy(owner)
    return head, sidecar


@pytest.mark.parametrize('owner_id', OWNERS)
def test_packed_header_snapshot_is_sparse_but_reads_stay_current(tmp_path, owner_id):
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    segments = owner / 'data/telemetry/task_calls_segments'
    max_segment_bytes = 3 * _OWNER_INDEX_MAX_ROW_BYTES
    inspector = TaskCallInspector(owner, owner_id=owner_id, cold_segment_max_bytes=max_segment_bytes)
    inspector.upsert_task_call(dict(task_id=TASK, started_at=START, status='running'))
    for sequence in (1, 2):
        inspector.append_round(TASK, _round(sequence), include_rounds=False)
    first = inspector.get_task_call_page(TASK, limit=1)
    before = _header_count(segments)
    assert first['rows'] == [_round(1)] and first['next_cursor']

    inspector.append_round(TASK, _round(3), include_rounds=False)
    assert _header_count(segments) == before

    reopened = TaskCallInspector(owner, owner_id=owner_id, cold_segment_max_bytes=max_segment_bytes)
    detail = reopened.get_task_call(TASK)
    assert detail['rounds'] == [_round(1), _round(2), _round(3)]
    assert detail['token_usage']['prompt_tokens'] == 6
    assert detail['rounds_coverage'] == {'status': 'complete', 'reason': 'covered'}
    resumed = reopened.get_task_call_page(TASK, limit=20, cursor=first['next_cursor'])
    assert resumed['rows'] == [_round(2)] and resumed['next_cursor'] is None
    current = reopened.get_task_call_page(TASK, limit=20)
    assert current['rows'] == detail['rounds']
    assert current['task']['token_usage'] == detail['token_usage']
    assert current['task']['_rounds']['timeline']['model_rounds'] == 3
    timeline = packed.read_packed_round_timeline(
        owner, TASK, owner_id=owner_id, summary_only=True, max_bytes=0, deadline=time.monotonic() + 10
    )
    assert timeline == ([], current['task']['_rounds']['timeline'], '')

    reopened.append_round(TASK, _round(4), include_rounds=False)
    assert _header_count(segments) == before + 1
    reopened.append_round(TASK, _round(5), include_rounds=False)
    assert _header_count(segments) == before + 1
    reopened.complete_task_call(TASK, 'failed', ended_at=START + 6)
    assert _header_count(segments) == before + 2
    current = reopened.get_task_call_page(TASK, limit=20)
    assert current['task']['status'] == 'failed'
    assert current['rows'] == [_round(sequence) for sequence in range(1, 6)]
    listed = reopened.list_task_calls(status='failed')
    assert [row['task_id'] for row in listed] == [TASK]

    scoped_round = dict(_round(6), root_run_id='root-1', run_id='child-1')
    reopened.append_round(TASK, scoped_round, include_rounds=False)
    assert _header_count(segments) == before + 3
    detail = reopened.get_task_call(TASK)
    assert detail['root_run_id'] == 'root-1'
    assert [run['run_id'] for run in detail['runs']] == ['child-1']


@pytest.mark.parametrize('owner_id', OWNERS)
def test_offline_unpack_recovers_uncheckpointed_rounds(tmp_path, owner_id):
    source = tmp_path / 'source/owners' / owner_id
    source.mkdir(parents=True)
    restore = tmp_path / 'restore/owners' / owner_id
    source_segments = source / 'data/telemetry/task_calls_segments'
    restore_segments = restore / 'data/telemetry/task_calls_segments'
    inspector = TaskCallInspector(source, owner_id=owner_id)
    inspector.upsert_task_call(dict(task_id=TASK, started_at=START, status='running'))
    for sequence in (1, 2, 3):
        inspector.append_round(TASK, _round(sequence), include_rounds=False)
    header_frames = [
        json.loads(raw)
        for frame, raw in _segment_frames(source_segments)
        if frame['original_relpath'].endswith(f'/{TASK}.json')
    ]
    assert header_frames[-1]['_rounds']['count'] == 1

    round_frames = {
        frame['pos']: raw
        for frame, raw in _segment_frames(source_segments)
        if frame['original_relpath'].endswith(f'/{TASK}.rounds.jsonl')
    }
    expected_rounds = b''.join(raw for _, raw in sorted(round_frames.items()))
    shutil.copytree(source_segments, restore_segments)

    receipt = packed.unpack_segments_to_legacy(restore)
    assert receipt['complete'] and receipt['conflicts'] == 0, receipt
    legacy = restore / 'data/telemetry/task_calls'
    metadata = legacy / f'{TASK}.json'
    sidecar = legacy / f'{TASK}.rounds.jsonl'
    original_metadata = metadata.read_bytes()
    restored = json.loads(original_metadata)
    assert restored['token_usage']['prompt_tokens'] == 6
    assert restored['_rounds']['count'] == 3
    assert restored['_rounds']['timeline']['model_rounds'] == 3
    assert sidecar.read_bytes() == expected_rounds
    expected_metadata = inspector._read(TASK)
    info = sidecar.stat()
    expected_metadata['_rounds']['stamp'] = [
        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    ]
    assert original_metadata == _encode(expected_metadata).encode()

    repeated = packed.unpack_segments_to_legacy(restore)
    assert repeated['complete'] and repeated['conflicts'] == repeated['restored'] == 0, repeated
    assert metadata.read_bytes() == original_metadata
    assert sidecar.read_bytes() == expected_rounds


@pytest.mark.parametrize('owner_id', OWNERS)
@pytest.mark.parametrize('index_committed', [False, True], ids=['before-index-commit', 'before-segment-confirmation'])
def test_sparse_round_publication_recovers_after_interruption(tmp_path, monkeypatch, owner_id, index_committed):
    owner = tmp_path / 'source/owners' / owner_id
    owner.mkdir(parents=True)
    segments = owner / 'data/telemetry/task_calls_segments'
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.upsert_task_call(dict(task_id=TASK, started_at=START, status='running'))
    inspector.append_round(TASK, _round(1), include_rounds=False)
    confirmed_rounds = b''.join(
        raw for frame, raw in _segment_frames(segments) if frame['original_relpath'].endswith('.rounds.jsonl')
    )

    index_metadata = packed._index_metadata

    def interrupt_index(db, row, pointer, progress=None):
        if progress is not None:
            raise OSError('interrupted before index commit')
        return index_metadata(db, row, pointer, progress)

    def interrupt_confirmation(fd, data, offset):
        raise OSError('interrupted before segment confirmation')

    with monkeypatch.context() as patch:
        if index_committed:
            patch.setattr(packed.os, 'pwrite', interrupt_confirmation)
            expected_error = 'TASK_PACK_ROUND_COMMITTED_PUBLICATION_PENDING'
        else:
            patch.setattr(packed, '_index_metadata', interrupt_index)
            expected_error = 'interrupted before index commit'
        with pytest.raises(OSError, match=expected_error):
            inspector.append_round(TASK, _round(2), include_rounds=False)

    count_after_interrupt = 2 if index_committed else 1
    assert inspector.get_task_call_page(TASK)['rows'] == [_round(i) for i in range(1, count_after_interrupt + 1)]

    def unpacked_count(restore, *, pending=False):
        receipt = packed.unpack_segments_to_legacy(restore)
        assert receipt['complete'] is not pending and receipt['conflicts'] == 0, receipt
        if pending:
            assert receipt['skipped'] > 0
            assert {error['reason'] for error in receipt['errors']} == {'TASK_PACK_ROLLBACK_PUBLICATION_PENDING'}
        metadata = restore / 'data/telemetry/task_calls' / f'{TASK}.json'
        return json.loads(metadata.read_bytes())['_rounds']['count']

    indexed = tmp_path / 'indexed/owners' / owner_id
    shutil.copytree(owner, indexed)
    assert unpacked_count(indexed) == count_after_interrupt

    detached = tmp_path / 'detached/owners' / owner_id
    shutil.copytree(segments, detached / 'data/telemetry/task_calls_segments')
    assert unpacked_count(detached, pending=True) == 1
    assert (detached.joinpath(*packed._LEGACY) / f'{TASK}.rounds.jsonl').read_bytes() == confirmed_rounds

    clone = tmp_path / 'clone/owners' / owner_id
    shutil.copytree(owner, clone)
    resumed = TaskCallInspector(clone, owner_id=owner_id)
    resumed_sequence = count_after_interrupt + 1
    resumed.append_round(TASK, _round(resumed_sequence), include_rounds=False)
    assert resumed.get_task_call_page(TASK)['rows'] == [_round(i) for i in range(1, resumed_sequence + 1)]
    repaired = tmp_path / 'repaired/owners' / owner_id
    shutil.copytree(clone / 'data/telemetry/task_calls_segments', repaired / 'data/telemetry/task_calls_segments')
    assert unpacked_count(repaired) == resumed_sequence


@pytest.mark.parametrize('owner_id', OWNERS)
def test_sparse_pack_version_is_durable_before_first_incompatible_write(tmp_path, monkeypatch, owner_id):
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.append_round(TASK, _round(1), create_if_missing=True, include_rounds=False)
    with packed._pack_db(owner) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 1
    assert inspector.get_task_call_page(TASK)['rows'] == [_round(1)]
    path = owner.joinpath(*packed._PACK_INDEX)
    legacy_queries = (
        ('SELECT * FROM task_calls WHERE task_id=?', (TASK,)),
        ('SELECT pos+raw_size,updated_at FROM rounds WHERE task_id=? AND generation=? ORDER BY pos DESC LIMIT 1',
         (TASK, inspector._read(TASK)['_rounds']['generation'])),
    )
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        for sql, arguments in legacy_queries:
            assert db.execute(sql, arguments).fetchone() is not None

    observed = []
    append_chunks = packed.append_chunks

    def record_version(fd, start, chunks, *, short_write_error):
        with packed._pack_db(owner) as db:
            observed.append(db.execute('PRAGMA user_version').fetchone()[0])
        return append_chunks(fd, start, chunks, short_write_error=short_write_error)

    with monkeypatch.context() as patch:
        patch.setattr(packed, 'append_chunks', record_version)
        inspector.append_round(TASK, _round(2), include_rounds=False)
    assert observed == [2]
    with packed._pack_db(owner) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 2
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        for sql, arguments in legacy_queries:
            with pytest.raises(sqlite3.OperationalError, match='no such table'):
                db.execute(sql, arguments)
    assert inspector.get_task_call_page(TASK)['rows'] == [_round(1), _round(2)]
    assert any(frame.get('codec') == 'zlib' for frame, _ in _segment_frames(owner.joinpath(*packed._SEGMENTS)))

    rename = os.rename

    def interrupt_before_parking_index(source, target, *, src_dir_fd, dst_dir_fd):
        if source == path.name:
            raise OSError('interrupted before parking the index')
        return rename(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(packed.os, 'rename', interrupt_before_parking_index)
        with pytest.raises(OSError, match='interrupted before parking the index'):
            packed.downgrade_task_call_pack_for_rollback(owner)
    assert path.exists() and not owner.joinpath(*packed._SEGMENTS).exists()
    with pytest.raises(ValueError, match='TASK_PACK_ROLLBACK_PREPARED'), packed._pack_db(owner, write=True):
        pytest.fail('未完成的降级仍允许写入')
    receipt = packed.downgrade_task_call_pack_for_rollback(owner)
    assert receipt['complete'] and not path.exists(), receipt
    archive = owner / receipt['archived_pack']
    assert (archive / path.name).is_file() and (archive / packed._SEGMENTS[-1]).is_dir()
    assert inspector.get_task_call_page(TASK)['rows'] == [_round(1), _round(2)]
    assert packed.downgrade_task_call_pack_for_rollback(owner)['complete']


@pytest.mark.parametrize('owner_id', OWNERS)
def test_newer_task_head_supersedes_orphaned_sparse_progress(tmp_path, owner_id):
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.append_round(TASK, _round(1), create_if_missing=True, include_rounds=False)
    inspector.append_round(TASK, _round(2), include_rounds=False)
    key = packed._HEAD_PROGRESS + TASK
    with packed._pack_db(owner) as db:
        progress = db.execute('SELECT value FROM progress WHERE key=?', (key,)).fetchone()[0]
    inspector.upsert_task_call(dict(task_id=TASK, title='新任务头'))
    with packed._pack_db(owner, write=True) as db:
        current = packed._indexed_head(db, TASK)
        assert current['updated_at'] >= json.loads(progress)['version']
        assert current['sha256'] != json.loads(progress)['base_sha256']
        db.execute('INSERT INTO progress VALUES (?,?)', (key, progress))

    page = inspector.get_task_call_page(TASK)
    assert page['task']['title'] == '新任务头' and page['rows'] == [_round(1), _round(2)]
    with packed._pack_db(owner) as db:
        assert db.execute('SELECT value FROM progress WHERE key=?', (key,)).fetchone()[0] == progress
    inspector.append_round(TASK, _round(3), include_rounds=False)
    with packed._pack_db(owner) as db:
        current = packed._indexed_head(db, TASK)
        assert current['head_progress'] is None or json.loads(current['head_progress'])['base_sha256'] == current['sha256']
    assert inspector.get_task_call_page(TASK)['rows'] == [_round(1), _round(2), _round(3)]


@pytest.mark.parametrize('owner_id', OWNERS)
@pytest.mark.parametrize('old_receipt', [False, True], ids=['frame-digest', 'legacy-round-pointer'])
def test_pending_sparse_publication_can_be_confirmed_before_committed_tail(tmp_path, monkeypatch, owner_id, old_receipt):
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.append_round(TASK, _round(1), create_if_missing=True, include_rounds=False)

    def interrupt_confirmation(fd, data, offset):
        raise OSError('interrupted before segment confirmation')

    with monkeypatch.context() as patch:
        patch.setattr(packed.os, 'pwrite', interrupt_confirmation)
        with pytest.raises(OSError, match='TASK_PACK_ROUND_COMMITTED_PUBLICATION_PENDING'):
            inspector.append_round(TASK, _round(2), include_rounds=False)

    with packed._pack_db(owner) as db:
        payload = db.execute('SELECT value FROM progress WHERE key=?', (packed._PENDING_PUBLICATION,)).fetchone()[0]
        name, offset, length, *_ = json.loads(payload)
    path = owner.joinpath(*packed._SEGMENTS, name)
    original = path.read_bytes()
    assert len(original) == offset + length and original[offset:].startswith(packed._UNPUBLISHED_FRAME)
    later = original.splitlines(keepends=True)[0]
    assert packed._decode_frame(later)[0].get('published') is None
    physical_tail = b'{"incomplete":'
    with path.open('ab') as stream:
        stream.write(later + physical_tail)
        stream.flush()
        os.fsync(stream.fileno())
    with closing(sqlite3.connect(owner.joinpath(*packed._PACK_INDEX))) as db, db:
        if old_receipt:
            db.execute('BEGIN IMMEDIATE')
            db.execute('ALTER TABLE task_calls_v2 RENAME TO task_calls')
            db.execute('ALTER TABLE rounds_v2 RENAME TO rounds')
            db.execute('PRAGMA user_version=1')
            db.execute(
                'UPDATE progress SET value=? WHERE key=?',
                (_encode((name, offset, length)), packed._PENDING_PUBLICATION),
            )
        db.execute(
            'UPDATE segments SET size=?,mtime_ns=?,last_offset=?,tail_sha=? WHERE name=?',
            (len(original) + len(later), path.stat().st_mtime_ns, len(original), packed.sha256_hex(later), name),
        )

    with packed._pack_db(owner, write=True) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 2
        assert db.execute('SELECT 1 FROM progress WHERE key=?', (packed._PENDING_PUBLICATION,)).fetchone() is None
        tail = db.execute('SELECT * FROM segments WHERE name=?', (name,)).fetchone()
        assert tail['tail_sha'] == packed.sha256_hex(later)
        assert tail['mtime_ns'] == path.stat().st_mtime_ns
    assert path.read_bytes() == (
        original[:offset] + packed._PUBLISHED_FRAME + original[offset + len(packed._UNPUBLISHED_FRAME):]
        + later + physical_tail
    )


@pytest.mark.parametrize('owner_id', OWNERS)
def test_rollback_replays_sparse_head_after_round_body_repacking(tmp_path, monkeypatch, owner_id):
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    for sequence in (1, 2, 3):
        inspector.append_round(TASK, _round(sequence), create_if_missing=True, include_rounds=False)
    expected = inspector.get_task_call_page(TASK)
    segments = owner.joinpath(*packed._SEGMENTS)
    suffix = [(frame, raw) for frame, raw in _segment_frames(segments) if frame.get('published') == 1]
    assert [json.loads(raw)['sequence'] for _, raw in suffix] == [2, 3]
    assert all(frame['pos'] > 0 for frame, _ in suffix)

    head, sidecar = _interrupt_rollback_before_task_head(owner, monkeypatch)
    expected_body = sidecar.read_bytes()
    last_revision = suffix[-1][0]['updated_at']
    migrated_revision = last_revision + 1_000_000
    os.utime(sidecar, ns=(migrated_revision, migrated_revision))
    with monkeypatch.context() as patch:
        # 旧版重包已发生时，仍要单独验证离线目录能从原稀疏帧重建任务头。
        patch.setattr(packed, '_checkpoint_sparse_head_before_repack', lambda *args: None, raising=False)
        for _ in range(30):
            receipt = packed.compact_legacy_task_calls_slice(owner, max_ms=500, allow_unlink=False)
            assert receipt['skipped'] == 0, receipt
            if receipt['complete']:
                break
        else:
            pytest.fail('轮次正文归档未完成')
    assert not head.exists()
    with packed._pack_db(owner) as db:
        body_positions = db.execute('SELECT pos,raw_size,updated_at FROM rounds WHERE task_id=?', (TASK,)).fetchall()
    assert [tuple(position) for position in body_positions] == [(0, len(expected_body), migrated_revision)]

    detached = tmp_path / 'detached' / 'owners' / owner_id
    shutil.copytree(segments, detached.joinpath(*packed._SEGMENTS))
    for restore in (owner, detached):
        rollback = packed.unpack_segments_to_legacy(restore)
        assert rollback['complete'] and rollback['conflicts'] == 0, rollback
        restored = restore.joinpath(*packed._LEGACY)
        metadata = json.loads((restored / head.name).read_bytes())
        assert metadata['_rounds']['count'] == 3
        assert metadata['token_usage'] == expected['task']['token_usage']
        assert metadata['_rounds']['timeline'] == expected['task']['_rounds']['timeline']
        restored_body = (restored / sidecar.name).read_bytes()
        assert restored_body == expected_body
        assert [json.loads(line)['row'] for line in restored_body.splitlines()[1:]] == expected['rows']
        repeated = packed.unpack_segments_to_legacy(restore)
        assert repeated['complete'] and repeated['restored'] == 0, repeated


@pytest.mark.parametrize('owner_id', OWNERS)
@pytest.mark.parametrize('repack', ['whole', 'staged', 'pre-fix'])
def test_offline_rollback_survives_retiring_isolated_sparse_proof(tmp_path, monkeypatch, owner_id, repack):
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    rows = [_round(sequence) for sequence in (1, 2, 3, 4)]
    if repack == 'staged':
        for row in rows[1:]:
            row['evidence'] = 'x' * (packed._ROUND_COPY_BYTES // 3)
    with monkeypatch.context() as patch:
        patch.setattr(packed.time, 'time', lambda: START)
        inspector.append_round(TASK, rows[0], create_if_missing=True, include_rounds=False)
        patch.setattr(packed.time, 'time', lambda: START + 86400)
        for row in rows[1:]:
            inspector.append_round(TASK, row, include_rounds=False)
    expected = inspector.get_task_call_page(TASK)
    with packed._pack_db(owner) as db:
        anchor = packed._indexed_head(db, TASK)
        sparse_progress = packed._head_progress(anchor)
        proofs = db.execute('SELECT DISTINCT segment FROM rounds WHERE task_id=? AND pos>0', (TASK,)).fetchall()
    assert sparse_progress['rounds']['count'] == 4 and len(proofs) == 1
    proof = proofs[0][0]
    assert proof != anchor['segment']
    segments = owner.joinpath(*packed._SEGMENTS)
    assert all(
        packed._decode_frame(line)[0].get('published') == 1 for line in (segments / proof).read_bytes().splitlines(True)
    )

    _, sidecar = _interrupt_rollback_before_task_head(owner, monkeypatch)
    expected_body = sidecar.read_bytes()
    migrated = sparse_progress['version'] + 1_000_000
    os.utime(sidecar, ns=(migrated, migrated))
    with monkeypatch.context() as patch:
        if repack == 'pre-fix':
            patch.setattr(packed, '_checkpoint_sparse_head_before_repack', lambda *args: None, raising=False)
        for _ in range(30):
            receipt = packed.compact_legacy_task_calls_slice(
                owner, now=START + 2 * 86400, max_ms=500, allow_unlink=False,
            )
            assert receipt['skipped'] == 0, receipt
            if receipt['complete']:
                break
        else:
            pytest.fail('轮次正文归档未完成')
    with packed._pack_db(owner) as db:
        replacement = db.execute('SELECT pos,raw_size,updated_at FROM rounds WHERE task_id=? ORDER BY pos', (TASK,)).fetchall()
        projected = packed._indexed_head(db, TASK)
        assert not packed._segment_referenced(db, proof)
    assert replacement[0]['pos'] == 0
    assert all(part['updated_at'] == migrated for part in replacement)
    assert sum(part['raw_size'] for part in replacement) == len(expected_body)
    assert len(replacement) == (2 if repack == 'staged' else 1)

    policy = owner / 'retention.json'
    policy.write_text(json.dumps(MemoryRetentionPolicy(audit_days=7).to_dict()))
    home = replace(home_paths(tmp_path), owner_home_dir=owner, owner_retention_json=policy)
    request = StorageLaneRequest(
        'task_call_telemetry', home, START + 400 * 86400, {'phase': 'segments'},
        StorageLaneBudget(10, 1024 * 1024, None), False, False, None, None,
    )
    for _ in range(12):
        deletion = packed.maintain_task_call_telemetry_lane(request)
        if deletion['cursor']['phase'] == 'tasks':
            break
        request = replace(request, cursor=deletion['cursor'])
    else:
        pytest.fail('过期稀疏轮次段退役未完成')
    assert not (segments / proof).exists()
    detached = tmp_path / 'detached' / 'owners' / owner_id
    shutil.copytree(segments, detached.joinpath(*packed._SEGMENTS))
    rollback = packed.unpack_segments_to_legacy(detached)
    assert rollback['complete'] and rollback['conflicts'] == 0, rollback
    restored = detached.joinpath(*packed._LEGACY)
    metadata = json.loads((restored / f'{TASK}.json').read_bytes())
    assert metadata['_rounds']['count'] == 4
    assert metadata['_rounds']['timeline'] == expected['task']['_rounds']['timeline']
    assert metadata['token_usage'] == expected['task']['token_usage']
    assert (restored / sidecar.name).read_bytes() == expected_body
    assert (packed._head_progress(projected) is not None) == (repack == 'pre-fix')


@pytest.mark.parametrize('owner_id', OWNERS)
@pytest.mark.parametrize(
    'reason', ['TASK_PACK_ROLLBACK_ROUND_SUFFIX_GAP', 'TASK_PACK_ROLLBACK_HEAD_ANCHOR_MISMATCH'],
    ids=['missing-round', 'wrong-anchor'],
)
def test_detached_rollback_rejects_invalid_published_suffix(tmp_path, owner_id, reason):
    owner = tmp_path / 'source/owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    for sequence in (1, 2, 3):
        inspector.append_round(TASK, _round(sequence), create_if_missing=True, include_rounds=False)

    detached = tmp_path / 'detached/owners' / owner_id
    detached_segments = detached.joinpath(*packed._SEGMENTS)
    shutil.copytree(owner.joinpath(*packed._SEGMENTS), detached_segments)
    published = []
    for path in detached_segments.glob('*.jsonl'):
        original = path.read_bytes().splitlines(keepends=True)
        kept = []
        for line in original:
            envelope, raw = packed._decode_frame(line)
            if envelope.get('published') == 1:
                sequence = json.loads(raw)['sequence']
                published.append(sequence)
                if sequence == 2:
                    if reason == 'TASK_PACK_ROLLBACK_ROUND_SUFFIX_GAP':
                        continue
                    changed = json.loads(line)
                    changed['base'][0] -= 1
                    line = (json.dumps(changed, separators=(',', ':')) + '\n').encode()
            kept.append(line)
        if kept != original:
            path.write_bytes(b''.join(kept))
    assert sorted(published) == [2, 3]

    result = packed.unpack_segments_to_legacy(detached)
    assert not result['complete'] and result['restored'] == 0, result
    assert result['errors'] == [dict(name=TASK, reason=reason)]
    legacy = detached / 'data/telemetry/task_calls'
    assert not (legacy / f'{TASK}.json').exists()
    assert not (legacy / f'{TASK}.rounds.jsonl').exists()


@pytest.mark.parametrize('owner_id', OWNERS)
def test_rollback_preserves_head_revision_after_latest_round(tmp_path, monkeypatch, owner_id):
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.append_round(TASK, _round(1), create_if_missing=True, include_rounds=False)
    previous_metadata = _encode(inspector._read(TASK)).encode()
    inspector.complete_task_call(TASK, 'succeeded', ended_at=START + 2)
    with packed._pack_db(owner) as db:
        head_revision = db.execute('SELECT updated_at FROM task_calls').fetchone()[0]
        round_revision = db.execute('SELECT max(updated_at) FROM rounds').fetchone()[0]
    existing_revision = (head_revision + round_revision) // 2
    assert round_revision < existing_revision < head_revision

    metadata = owner / 'data/telemetry/task_calls' / f'{TASK}.json'
    install_image = packed._install_image

    def publish_legacy_head_before_install(home, name, chunks, updated, expected_size=None):
        if name == metadata.name:
            # 在展开已查过散文件之后、原位写入检查之前发布较旧任务头。
            assert not metadata.exists()
            metadata.write_bytes(previous_metadata)
            os.utime(metadata, ns=(existing_revision, existing_revision))
        return install_image(home, name, chunks, updated, expected_size)

    monkeypatch.setattr(packed, '_install_image', publish_legacy_head_before_install)
    result = packed.unpack_segments_to_legacy(owner)
    assert result['complete'] and result['conflicts'] == 0, result
    assert json.loads(metadata.read_bytes())['status'] == 'succeeded'


@pytest.mark.parametrize('owner_id', OWNERS)
def test_expired_unreferenced_head_segment_retires_before_live_rounds(tmp_path, monkeypatch, owner_id):
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    with monkeypatch.context() as patch:
        patch.setattr(packed.time, 'time', lambda: START)
        inspector.append_round(TASK, _round(1), create_if_missing=True, include_rounds=False)
        inspector.append_round(TASK, _round(2), include_rounds=False)
        inspector.upsert_task_call(dict(task_id=TASK, title='原任务头'))
    with packed._pack_db(owner) as db:
        old_head = db.execute('SELECT segment FROM task_calls').fetchone()[0]
        live_rounds = db.execute('SELECT segment FROM rounds').fetchone()[0]
    assert old_head != live_rounds

    with monkeypatch.context() as patch:
        patch.setattr(packed.time, 'time', lambda: START + 86400)
        inspector.upsert_task_call(dict(task_id=TASK, title='新任务头'))
    with packed._pack_db(owner) as db:
        new_head = db.execute('SELECT segment FROM task_calls').fetchone()[0]
    assert new_head not in (old_head, live_rounds)
    directory = owner.joinpath(*packed._SEGMENTS)
    before = {path.name: path.read_bytes() for path in directory.glob('*.jsonl')}
    assert set(before) == {old_head, live_rounds, new_head}

    policy = owner / 'retention.json'
    home = replace(home_paths(tmp_path), owner_home_dir=owner, owner_retention_json=policy)
    request = StorageLaneRequest(
        'task_call_telemetry', home, START + 400 * 86400, {'phase': 'segments'},
        StorageLaneBudget(10, 1024 * 1024, None), False, False, None, None,
    )
    policy.write_text(json.dumps(MemoryRetentionPolicy(audit_days=7, legal_hold=True).to_dict()))
    held = packed.maintain_task_call_telemetry_lane(request)
    assert held['deferred_reason'] == 'legal_hold' and held['deleted_items'] == 0
    assert (directory / old_head).read_bytes() == before[old_head]

    policy.write_text(json.dumps(MemoryRetentionPolicy(audit_days=7).to_dict()))
    deleted = 0
    for _ in range(len(before) + 1):
        result = packed.maintain_task_call_telemetry_lane(request)
        deleted += result['deleted_items']
        if result['cursor'].get('phase') == 'tasks':
            break
        request = replace(request, cursor=result['cursor'])
    else:
        pytest.fail('封段回收未完成')
    assert deleted == 1
    assert {path.name: path.read_bytes() for path in directory.glob('*.jsonl')} == {
        name: before[name] for name in (live_rounds, new_head)
    }
    detail = inspector.get_task_call(TASK)
    assert detail['title'] == '新任务头' and detail['rounds'] == [_round(1), _round(2)]
    rollback = packed.unpack_segments_to_legacy(owner)
    assert rollback['complete'] and rollback['conflicts'] == 0, rollback


@pytest.mark.parametrize('owner_id', OWNERS)
def test_detached_rollback_uses_authoritative_anchor_over_migrated_head(tmp_path, owner_id):
    owner = tmp_path / 'source/owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.upsert_task_call(dict(task_id=TASK, title='权威任务头', started_at=START, status='running'))
    inspector.append_round(TASK, _round(1), include_rounds=False)
    loose = dict(inspector._read(TASK), title='应忽略的旧任务头')
    inspector.append_round(TASK, _round(2), include_rounds=False)
    with packed._pack_db(owner) as db:
        anchor_revision = db.execute('SELECT updated_at FROM task_calls').fetchone()[0]
        sparse_revision = db.execute('SELECT max(updated_at) FROM rounds').fetchone()[0]
    loose_revision = (anchor_revision + sparse_revision) // 2
    assert anchor_revision < loose_revision < sparse_revision

    legacy = owner.joinpath(*packed._LEGACY)
    legacy.mkdir()
    loose_path = legacy / f'{TASK}.json'
    loose_raw = _encode(loose).encode()
    loose_path.write_bytes(loose_raw)
    os.utime(loose_path, ns=(loose_revision, loose_revision))
    for _ in range(30):
        receipt = packed.compact_legacy_task_calls_slice(owner, max_ms=500, allow_unlink=False)
        assert receipt['skipped'] == 0, receipt
        if receipt['complete']:
            break
    else:
        pytest.fail('旧任务头归档未完成')
    assert loose_path.read_bytes() == loose_raw
    assert any(raw == loose_raw for _, raw in _segment_frames(owner.joinpath(*packed._SEGMENTS)))
    inspector.append_round(TASK, _round(3), include_rounds=False)
    detail = inspector.get_task_call(TASK)
    assert detail['title'] == '权威任务头'
    assert detail['rounds'] == [_round(sequence) for sequence in (1, 2, 3)]

    detached = tmp_path / 'detached/owners' / owner_id
    shutil.copytree(owner.joinpath(*packed._SEGMENTS), detached.joinpath(*packed._SEGMENTS))
    rollback = packed.unpack_segments_to_legacy(detached)
    assert rollback['complete'] and rollback['conflicts'] == 0, rollback
    restored_legacy = detached.joinpath(*packed._LEGACY)
    restored = json.loads((restored_legacy / f'{TASK}.json').read_bytes())
    assert restored['title'] == detail['title']
    assert restored['token_usage'] == detail['token_usage']
    assert restored['_rounds']['count'] == 3
    restored_rounds = (restored_legacy / f'{TASK}.rounds.jsonl').read_bytes().splitlines()
    assert [json.loads(line)['row'] for line in restored_rounds[1:]] == detail['rounds']
