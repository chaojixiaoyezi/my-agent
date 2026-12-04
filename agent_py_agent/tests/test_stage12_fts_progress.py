from itertools import count, islice

import pytest

from agent_py_agent.agent.local_storage import maintenance
from agent_py_agent.agent.local_storage.store import LocalStore


def _write_record(store, identifier, content):
    store.upsert_record(source_type='memory', source_id=identifier, record_id=identifier,
                        title=identifier, content=content)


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


@pytest.mark.parametrize('new_ids', [False, True])
def test_managed_body_writes_preserve_verify_and_map_cursors(tmp_path, new_ids):
    store = LocalStore(tmp_path / 'local.db')
    writer = LocalStore(store.db_path)
    for index in range(24):
        _write_record(store, f'record-{index}', 'original indexed content')
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    for _ in range(100):
        with store._connection() as conn:
            job = maintenance._fts_job(conn)
        if job['phase'] == 'verify' and job['verify_cursor'] is not None:
            break
        store.rebuild_fts_step(max_rows=1, max_ms=1000)
    else:
        raise AssertionError('verification cursor did not initialize')

    order = {'verify': 0, 'map_gc': 1, 'map': 2, 'complete': 3}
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


def test_untracked_rename_in_managed_bucket_invalidates_witness(tmp_path):
    store = LocalStore(tmp_path / 'local.db')
    writer = LocalStore(store.db_path)
    name = 'managed'
    managed_path = store._content_file(name)
    external = next(f'other-{number}' for number in range(2048)
                    if store._content_file(f'other-{number}').parent == managed_path.parent)
    _write_record(store, name, 'original managed body')
    _write_record(store, external, 'original external body')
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
