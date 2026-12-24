from itertools import count, islice

import pytest

from agent_py_agent.agent.local_storage import maintenance
from agent_py_agent.agent.local_storage.store import LocalStore


def _write_record(store, identifier, content):
    store.upsert_record(source_type='memory', source_id=identifier, record_id=identifier,
                        title=identifier, content=content)


def _write_sharded_record(store, identifier, content):
    from agent_py_agent.agent.local_storage.body_chunks import delete_stored_body_in

    _write_record(store, identifier, content)
    path = store._content_file(identifier)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    with store._connection() as conn:
        conn.execute('UPDATE records SET content_path=? WHERE id=?', (store._stored_path(path), identifier))
        delete_stored_body_in(conn, identifier)
        conn.commit()


def test_fts_migrates_old_delta_in_place_and_coalesces_new_writes(tmp_path):
    store = LocalStore(tmp_path / 'local.db')
    _write_record(store, 'repeated', 'original content')
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    with store._connection() as conn:
        # Restore the exact previous capture layout and a persisted pre-upgrade backlog.
        for name in maintenance._fts_capture_sql():
            conn.execute('DROP TRIGGER ' + name)
        conn.execute('DROP TABLE maintenance_fts_delta_pending')
        for statement in maintenance._fts_capture_sql(legacy=True).values():
            conn.execute(statement)
        conn.execute('UPDATE maintenance_fts_job SET state=?',
                     (maintenance._fts_pack(maintenance._read_rebuild_state(conn)),))
        job_id = maintenance._fts_job(conn)['job_id']
        rid = conn.execute('SELECT rowid FROM records').fetchone()[0]
        backlog = 16384
        conn.executemany('INSERT INTO maintenance_fts_delta(job_id,rid) VALUES(?,?)',
                         ((job_id, rid) for _ in range(backlog)))
        conn.commit()

    report = store.rebuild_fts_step(max_rows=128, max_ms=1000)
    assert report['job_id'] == job_id and report['progressed']
    for version in range(32):
        _write_record(store, 'repeated', f'convergent index content {version}')
    with store._connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM maintenance_fts_delta_pending').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM maintenance_fts_delta').fetchone()[0] == backlog - 128 + 1
    for _ in range(256):
        report = store.rebuild_fts_step(max_rows=256, max_ms=5000)
        if report['status'] == 'complete':
            assert report['copied'] == 1
            break
    else:
        raise AssertionError('legacy backlog did not converge')
    with store._connection() as conn:
        assert maintenance._fts_job(conn)['job_id'] == job_id
        assert conn.execute('SELECT 1 FROM maintenance_fts_delta').fetchone() is None
        assert conn.execute('SELECT 1 FROM maintenance_fts_delta_pending').fetchone() is None
        assert conn.execute(
            "SELECT content FROM records_fts WHERE records_fts MATCH 'convergent'"
        ).fetchone()[0] == 'convergent index content 31'


def test_fts_copy_commits_exact_slice_across_unrelated_writer(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / 'local.db')
    for identifier in ('first', 'second', 'third'):
        _write_record(store, identifier, 'original content')
    writer = LocalStore(store.db_path)
    prepare = store._prepare_fts_rebuild

    def prepare_with_write():
        snapshot = prepare()
        if snapshot.mode == 'copy':
            _write_record(writer, 'third', 'updated concurrent content')
        return snapshot

    with monkeypatch.context() as context:
        context.setattr(store, '_prepare_fts_rebuild', prepare_with_write)
        report = store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    assert report['progressed'] and report['copied'] == 1
    assert store.rebuild_fts() == 3
    with store._connection() as conn:
        assert [row[0] for row in conn.execute(
            "SELECT id FROM records_fts WHERE records_fts MATCH 'concurrent'"
        )] == ['third']


def test_fts_pending_update_captures_both_old_and_new_rowid(tmp_path):
    store = LocalStore(tmp_path / 'local.db')
    _write_record(store, 'moving', 'original indexed body')
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    with store._connection() as conn:
        rid = conn.execute("SELECT rowid FROM records WHERE id='moving'").fetchone()[0]
        conn.execute("UPDATE records SET title='updated title' WHERE rowid=?", (rid,))
        new_rid = rid + 17
        conn.execute('UPDATE records SET rowid=? WHERE rowid=?', (new_rid, rid))
        conn.commit()
        assert {row[0] for row in conn.execute('SELECT rid FROM maintenance_fts_delta_pending')} == {rid, new_rid}
    assert store.rebuild_fts() == 1
    with store._connection() as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT rowid,id FROM records_fts WHERE records_fts MATCH 'updated'"
        )] == [(new_rid, 'moving')]


@pytest.mark.parametrize(
    ('new_ids', 'start_phase'), [(False, 'verify'), (True, 'verify'), (False, 'delta')],
)
def test_managed_body_writes_preserve_verify_and_map_cursors(tmp_path, new_ids, start_phase):
    store = LocalStore(tmp_path / 'local.db')
    writer = LocalStore(store.db_path)
    for index in range(24):
        _write_record(store, f'record-{index}', 'original indexed content')
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    for _ in range(100):
        with store._connection() as conn:
            job = maintenance._fts_job(conn)
        if job['phase'] == start_phase and (start_phase == 'delta' or job['verify_cursor'] is not None):
            break
        store.rebuild_fts_step(max_rows=1, max_ms=1000)
    else:
        raise AssertionError(f'{start_phase} did not initialize')

    order = {'delta': 0, 'verify': 1, 'map_gc': 2, 'map': 3, 'complete': 4}
    bucket = store._content_file('record-0').parent
    matching_ids = (f'new-{number}' for number in count()
                    if store._content_file(f'new-{number}').parent == bucket)
    ids = islice(matching_ids, 200) if new_ids else ('record-0' for _ in range(200))
    for version, identifier in enumerate(ids):
        _write_record(writer, identifier, f'continuous latest version {version}')
        with store._connection() as conn:
            before = maintenance._fts_job(conn)
        store.rebuild_fts_step(max_rows=2 if new_ids else 1, max_ms=1000)
        with store._connection() as conn:
            after = maintenance._fts_job(conn)
        if before['phase'] == 'delta':
            assert after['phase'] == 'verify'
        assert order[after['phase']] >= order[before['phase']]
        if before['phase'] == after['phase'] and before['verify_cursor'] is not None:
            assert after['verify_cursor'] >= before['verify_cursor']
        if after['phase'] == 'complete':
            break
    else:
        raise AssertionError('managed writes prevented publication')
    with store._connection() as conn:
        assert conn.execute(
            "SELECT content FROM records_fts WHERE records_fts MATCH 'continuous' AND id=?",
            (identifier,),
        ).fetchone()[0] == f'continuous latest version {version}'
        assert {tuple(row) for row in conn.execute(
            'SELECT fts_rid,record_id FROM maintenance_fts_retired_map'
        )} == {tuple(row) for row in conn.execute('SELECT rowid,id FROM maintenance_fts_retired')}
    assert store.delete_record(identifier)
    with store._connection() as conn:
        assert conn.execute(
            'SELECT 1 FROM maintenance_fts_retired WHERE id=? LIMIT 1', (identifier,),
        ).fetchone() is None
        assert {tuple(row) for row in conn.execute('SELECT rowid,id FROM maintenance_fts_retired')} == {
            tuple(row) for row in conn.execute('SELECT fts_rid,record_id FROM maintenance_fts_retired_map')
        }


def test_initial_delta_keeps_another_writers_post_prepare_tail(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / 'local.db')
    writer = LocalStore(store.db_path)
    _write_record(store, 'first', 'original first content')
    _write_record(store, 'second', 'original second content')
    store.rebuild_fts_step(max_rows=2, max_ms=1000, start_new=True)
    with store._connection() as conn:
        original = maintenance._fts_job(conn)
    assert original['phase'] == 'delta'
    _write_record(writer, 'first', 'first updated content')

    prepare = store._prepare_fts_rebuild

    def prepare_with_tail():
        snapshot = prepare()
        assert snapshot.mode == 'delta' and len(snapshot.tokens) == 1
        _write_record(writer, 'second', 'second concurrently updated content')
        writer.record_event('during_fts_prepare')
        return snapshot

    with monkeypatch.context() as context:
        context.setattr(store, '_prepare_fts_rebuild', prepare_with_tail)
        report = store.rebuild_fts_step(max_rows=1, max_ms=1000)
    assert report['progressed'] and report['job_id'] == original['job_id']
    with store._connection() as conn:
        current = maintenance._fts_job(conn)
        assert current['phase'] == 'delta' and current['ack'] > original['ack']
        assert [row[0] for row in conn.execute(
            'SELECT records.id FROM maintenance_fts_delta JOIN records '
            'ON records.rowid=maintenance_fts_delta.rid WHERE seq>?', (current['ack'],),
        )] == ['second']

    assert store.rebuild_fts() == 2
    with store._connection() as conn:
        assert {tuple(row) for row in conn.execute(
            "SELECT id,content FROM records_fts WHERE records_fts MATCH 'updated'"
        )} == {('first', 'first updated content'), ('second', 'second concurrently updated content')}
        assert conn.execute("SELECT 1 FROM events WHERE event_type='during_fts_prepare'").fetchone()
        assert maintenance._fts_job(conn)['job_id'] == original['job_id']


def test_untracked_rename_in_managed_bucket_invalidates_witness(tmp_path):
    store = LocalStore(tmp_path / 'local.db')
    writer = LocalStore(store.db_path)
    name = 'managed'
    managed_path = store._content_file(name)
    external = next(f'other-{number}' for number in range(2048)
                    if store._content_file(f'other-{number}').parent == managed_path.parent)
    _write_sharded_record(store, name, 'original managed body')
    _write_sharded_record(store, external, 'original external body')
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    for _ in range(32):
        with store._connection() as conn:
            job = maintenance._fts_job(conn)
        if job['phase'] == 'verify':
            break
        store.rebuild_fts_step(max_rows=1, max_ms=1000)
    else:
        raise AssertionError('verification did not initialize')

    path = store._content_file(external)
    replacement = path.with_suffix('.replacement')
    replacement.write_text('external replacement needs a recheck', encoding='utf-8')
    replacement.replace(path)
    _write_record(writer, name, 'canonical managed replacement')
    store.rebuild_fts_step(max_rows=1, max_ms=1000)
    with store._connection() as conn:
        assert maintenance._fts_job(conn)['phase'] == 'delta'
    assert store.rebuild_fts() == 2
    with store._connection() as conn:
        assert conn.execute(
            "SELECT id FROM records_fts WHERE records_fts MATCH 'recheck'"
        ).fetchone()[0] == external


def test_verified_slice_survives_managed_commit_after_prepare(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / 'local.db')
    writer = LocalStore(store.db_path)
    for identifier in ('scan-first', 'scan-middle', 'concurrent-last'):
        _write_record(store, identifier, 'original indexed content')
    store.rebuild_fts_step(max_rows=1, max_ms=5000, start_new=True)
    for _ in range(24):
        with store._connection() as conn:
            job = maintenance._fts_job(conn)
        if job['phase'] == 'verify':
            break
        store.rebuild_fts_step(max_rows=1, max_ms=5000)
    else:
        raise AssertionError('verification phase did not start')
    prepare = store._prepare_fts_rebuild

    def prepare_with_write():
        snapshot = prepare()
        assert snapshot.mode == 'verify' and snapshot.selected
        _write_record(writer, 'concurrent-last', 'interleaved committed content')
        return snapshot

    with monkeypatch.context() as context:
        context.setattr(store, '_prepare_fts_rebuild', prepare_with_write)
        report = store.rebuild_fts_step(max_rows=1, max_ms=5000)
    assert report['progressed']
    with store._connection() as conn:
        job = maintenance._fts_job(conn)
        assert job['phase'] == 'verify' and job['verify_cursor'] is not None


def test_fts_downgrade_retires_only_markers_and_can_reupgrade(tmp_path):
    from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint

    store = LocalStore(tmp_path / 'local.db')
    for identifier in ('first', 'second', 'third'):
        _write_record(store, identifier, 'original indexed content')
    store.rebuild_fts_step(max_rows=1, max_ms=5000, start_new=True)
    for _ in range(32):
        with store._connection() as conn:
            job = maintenance._fts_job(conn)
        if job['phase'] == 'verify':
            break
        store.rebuild_fts_step(max_rows=1, max_ms=5000)
    else:
        raise AssertionError('verification phase did not start')
    for identifier in ('first', 'second', 'third'):
        _write_record(store, identifier, 'latest indexed content')
    with store._connection() as conn:
        job_id = maintenance._fts_job(conn)['job_id']
        before = [tuple(row) for row in conn.execute('SELECT * FROM maintenance_fts_delta ORDER BY seq')]
    options = dict(target='1203', target_schema_fingerprint=_local_schema_fingerprint(True), max_rows=1)
    wrong = store.prepare_fts_downgrade_step(**options, expected_job_id='1' * 32)
    assert wrong['code'] == 'FTS_DOWNGRADE_JOB_CHANGED' and not wrong['ready']
    assert not store.prepare_fts_downgrade_step(target='1117')['ready']
    with store._connection() as conn:
        blocked = store.prepare_fts_downgrade_step(**options, expected_job_id=job_id)
        assert not blocked['ready'] and blocked['effect_outcome'] == 'not_started'
        assert conn.execute('SELECT COUNT(*) FROM maintenance_fts_delta_pending').fetchone()[0] == 3
    for _ in range(3):
        result = store.prepare_fts_downgrade_step(**options, expected_job_id=job_id)
        assert result['status'] == 'retry' and result['retired_markers'] == 1
        with store._connection() as conn:
            assert [tuple(row) for row in conn.execute('SELECT * FROM maintenance_fts_delta ORDER BY seq')] == before
    result = store.prepare_fts_downgrade_step(**options, expected_job_id=job_id)
    assert result['ready'] and result['phase'] == 'delta'
    with store._connection() as conn:
        job = maintenance._fts_job(conn)
        assert job['job_id'] == job_id and job['state'] == maintenance._fts_pack(maintenance._read_rebuild_state(conn))
        assert maintenance._fts_pending_delta_schema(conn) is None
        assert not maintenance._fts_witness_available(conn)
        assert [tuple(row) for row in conn.execute('SELECT * FROM maintenance_fts_delta ORDER BY seq')] == before
    assert store.prepare_fts_downgrade_step(**options, expected_job_id=job_id)['effect_outcome'] == 'not_started'
    _write_record(store, 'second', 'post downgrade write')
    store.rebuild_fts_step(max_rows=1, max_ms=5000)
    with store._connection() as conn:
        assert maintenance._fts_job(conn)['job_id'] == job_id
        assert maintenance._fts_pending_delta_schema(conn) is not None
        assert [row[0] for row in conn.execute(
            "SELECT id FROM records_fts WHERE records_fts MATCH 'post downgrade'"
        )] == ['second']


def test_fts_1117_flat_conversion_preserves_independent_hashed_backup(tmp_path, monkeypatch):
    from shutil import copytree

    from agent_py_agent.agent.io import sqlite_pool
    from agent_py_agent.agent.local_storage import fts_downgrade_flat
    from agent_py_agent.agent.local_storage.events import _LOCAL_CONNECTION_TIMEOUT
    from agent_py_agent.agent.local_storage.fts_downgrade_flat import prepare_fts_1117_flat_step
    from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint
    from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

    source = LocalStore(tmp_path / 'source' / 'local.db')
    for identifier in ('first', 'second', 'third'):
        _write_sharded_record(source, identifier, f'body for {identifier}')
    source.rebuild_fts_step(max_rows=1, max_ms=5000, start_new=True)
    with source._connection() as conn:
        initial = maintenance._fts_job(conn)
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    target_root = tmp_path / 'target'
    copytree(source.root, target_root)
    target = LocalStore(target_root / 'local.db')
    options = dict(expected_job_id=initial['job_id'], max_rows=1)
    fingerprint = _local_schema_fingerprint(True)

    source_bytes, target_bytes = source.db_path.read_bytes(), target.db_path.read_bytes()
    with monkeypatch.context() as context:
        ledger = sqlite_pool._CapacityLedger()
        context.setattr(sqlite_pool, '_CAPACITY', ledger)
        context.setattr(sqlite_pool, '_APPLIED_LIMITS', sqlite_pool._AppliedSqliteLimits())
        context.setattr(sqlite_pool, 'SQLITE_CONNECTIONS_PER_DB_COUNT', 1)
        context.setattr(sqlite_pool, '_fd_soft_limit', lambda: 100_000)
        reservation = sqlite_pool.reserve_sqlite_connection(source.db_path)
        try:
            refused = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, **options)
        finally:
            reservation.release()

        # 进程仅余一位时，来源实际打开，随后目标连接在真正打开前被拒绝。
        context.setattr(sqlite_pool, 'SQLITE_CONNECTIONS_PER_PROCESS_COUNT', 1)
        source_key = ('sqlite', sqlite_pool._absolute(source.db_path), 'ordinary')
        target_refusals = []
        reserve = sqlite_pool.reserve_sqlite_connection

        def observe_reservation(path, *, fds=None):
            try:
                return reserve(path, fds=fds)
            except RuntimeDatabaseDeferred:
                target_refusals.append((sqlite_pool._absolute(path), ledger.by_db[source_key]))
                raise

        context.setattr(sqlite_pool, 'reserve_sqlite_connection', observe_reservation)
        token = _LOCAL_CONNECTION_TIMEOUT.set(0.0)
        try:
            target_refused = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, **options)
        finally:
            _LOCAL_CONNECTION_TIMEOUT.reset(token)
        assert target_refusals and set(target_refusals) == {(sqlite_pool._absolute(target.db_path), 1)}
        assert not ledger.by_db

    assert refused['status'] == 'retry' and refused['effect_outcome'] == 'not_started'
    assert refused['code'] == 'RUNTIME_DB_RECOVERY_DEFERRED'
    assert refused['detail'] == 'sqlite_connection_capacity_database' and refused['processed'] == 0
    assert target_refused['status'] == 'retry' and target_refused['effect_outcome'] == 'not_started'
    assert target_refused['code'] == 'RUNTIME_DB_RECOVERY_DEFERRED'
    assert target_refused['detail'] == 'sqlite_connection_capacity_process' and target_refused['processed'] == 0
    assert (source.db_path.read_bytes(), target.db_path.read_bytes()) == (source_bytes, target_bytes)
    assert not target._legacy_content_file('first').exists()

    def after_leaf_before_path_commit(*_args):
        raise BlockingIOError('deterministic interruption after a staged exact flat body')

    with monkeypatch.context() as context:
        context.setattr(fts_downgrade_flat, '_commit_flat', after_leaf_before_path_commit)
        outcome = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, **options)
    assert outcome['status'] == 'blocked' and outcome['effect_outcome'] == 'committed'
    assert target._content_file('first').is_file() and target._legacy_content_file('first').is_file()

    import os

    registry = target.files_dir / '.fts-1117-name-claims'
    required_fsyncs = {path.stat().st_ino for path in (target.files_dir, registry, registry / 'first.txt')}
    synced = set()
    native_fsync = os.fsync

    def record_fsync(descriptor):
        synced.add(os.fstat(descriptor).st_ino)
        native_fsync(descriptor)

    target = LocalStore(target_root / 'local.db')
    with monkeypatch.context() as context:
        context.setattr(os, 'fsync', record_fsync)
        outcome = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, max_rows=1)
    assert outcome['status'] == 'retry' and required_fsyncs <= synced
    for _ in range(16):
        result = prepare_fts_1117_flat_step(
            target, source.db_path, fingerprint, **options,
        )
        assert result['status'] != 'blocked', result
        if result['ready']:
            break
    else:
        raise AssertionError('flat body conversion did not reach ready')
    for identifier in ('first', 'second', 'third'):
        assert source._content_file(identifier).read_text() == f'body for {identifier}'
        assert not target._content_file(identifier).exists()
        assert target._legacy_content_file(identifier).read_text() == f'body for {identifier}'
    with target._connection() as conn:
        job = maintenance._fts_job(conn)
        assert job['job_id'] == initial['job_id'] and job['ack'] == initial['ack']
        assert maintenance._fts_pending_delta_schema(conn) is None
        assert conn.execute('SELECT COUNT(*) FROM maintenance_fts_delta').fetchone()[0] == 3
        assert [row[0] for row in conn.execute('SELECT content_path FROM records ORDER BY rowid')] == [
            'files/first.txt', 'files/second.txt', 'files/third.txt',
        ]


@pytest.mark.parametrize(('missing_id', 'present_id'), [('MixedCase', 'mixedcase'), ('é', 'e\u0301')])
def test_fts_1117_reserves_native_alias_for_missing_body(tmp_path, missing_id, present_id):
    from shutil import copytree

    from agent_py_agent.agent.local_storage.fts_downgrade_flat import prepare_fts_1117_flat_step
    from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint

    probe = tmp_path / 'native-name-probe'
    probe.mkdir()
    (probe / f'{missing_id}.txt').touch()
    aliased = (probe / f'{present_id}.txt').exists()

    source = LocalStore(tmp_path / 'source' / 'local.db')
    _write_sharded_record(source, missing_id, 'original missing preview')
    _write_sharded_record(source, present_id, 'independent present body')
    source._content_file(missing_id).unlink()
    with source._connection() as conn:
        previous = maintenance._fts_job(conn)
    maintenance._fts_start(source, previous)
    with source._connection() as conn:
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    target_root = tmp_path / 'target'
    copytree(source.root, target_root)
    target = LocalStore(target_root / 'local.db')
    fingerprint = _local_schema_fingerprint(True)
    first = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, max_rows=1)
    assert first['status'] == 'retry' and first['processed'] == 1
    second = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, max_rows=1)
    if aliased:
        assert second['status'] == 'blocked' and second['code'] == 'FTS_FLAT_NAME_COLLISION'
        assert not target._legacy_content_file(missing_id).exists()
        assert target._content_file(present_id).read_text() == 'independent present body'
    else:
        assert second['status'] == 'retry' and second['processed'] == 1
        assert not target._legacy_content_file(missing_id).exists()
        assert target._legacy_content_file(present_id).read_text() == 'independent present body'
    assert source._content_file(present_id).read_text() == 'independent present body'


def test_fts_1117_admits_one_body_above_normal_slice_limit(tmp_path):
    import hashlib
    from shutil import copytree

    from agent_py_agent.agent.contracts.storage_lane_budget import STORAGE_LANE_SLICE_BYTES
    from agent_py_agent.agent.local_storage.fts_downgrade_flat import prepare_fts_1117_flat_step
    from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint

    source = LocalStore(tmp_path / 'source' / 'local.db')
    _write_sharded_record(source, 'large', 'preview')
    _write_sharded_record(source, 'next', 'second body')
    raw = b'x' * (STORAGE_LANE_SLICE_BYTES + 1)
    source._content_file('large').write_bytes(raw)
    with source._content_file('next').open('r+b') as huge:
        huge.truncate(maintenance._FTS_SYNC_SINGLE_MAX_BYTES + 1)
    with source._connection() as conn:
        conn.execute("UPDATE records SET content_hash=? WHERE id='large'", (hashlib.sha256(raw).hexdigest(),))
        conn.commit()
        prior = maintenance._fts_job(conn)
    maintenance._fts_start(source, prior)
    with source._connection() as conn:
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    target_root = tmp_path / 'target'
    copytree(source.root, target_root)
    target = LocalStore(target_root / 'local.db')
    fingerprint = _local_schema_fingerprint(True)
    first = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, max_rows=8)
    assert first['status'] == 'retry' and first['processed'] == 1
    assert target._legacy_content_file('large').read_bytes() == raw
    assert not target._legacy_content_file('next').exists()
    second = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, max_rows=8)
    assert second['status'] == 'retry' and second['processed'] == 0
    assert not target._content_file('large').exists()
    assert not target._legacy_content_file('next').exists()
    third = prepare_fts_1117_flat_step(target, source.db_path, fingerprint, max_rows=8)
    assert third['status'] == 'blocked' and third['code'] == 'FTS_FLAT_BODY_TOO_LARGE'
    assert third['required_bytes'] == third['limit_bytes'] + 1
    assert target._content_file('next').stat().st_size == third['required_bytes']
    assert source._content_file('large').read_bytes() == raw
