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
    assert store.rebuild_fts() == 1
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
