"""验证旧捕获布局在空去重表遗留时可续跑，仍拒绝无法核实的去重标记。"""

import pytest

from agent_py_agent.agent.local_storage import maintenance
from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint
from agent_py_agent.agent.local_storage.store import LocalStore


@pytest.mark.parametrize("action", ["upgrade", "reject_marker", "retry_downgrade"])
def test_old_capture_second_upgrade_with_pending_table(tmp_path, action):
    store = LocalStore(tmp_path / "local.db")
    for identifier in ("first", "second", "third"):
        store.upsert_record(source_type="fixture", source_id=identifier, record_id=identifier,
                            title=identifier, content="baseline text")
    started = store.rebuild_fts_step(max_rows=1, max_ms=5000, start_new=True)
    job_id = started["job_id"]
    options = dict(target="1203", target_schema_fingerprint=_local_schema_fingerprint(True),
                   expected_job_id=job_id, max_rows=16)
    downgraded = store.prepare_fts_downgrade_step(**options)
    assert downgraded["ready"], downgraded
    store.upsert_record(source_type="fixture", source_id="second", record_id="second",
                        title="second", content="legacy queue replay token")
    with store._connection() as conn:
        before = maintenance._fts_job(conn)
        assert before["state"] == maintenance._fts_pack(maintenance._read_rebuild_state(conn))
        assert maintenance._fts_pending_delta_schema(conn) is None
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name GLOB 'maintenance_fts_*'"
        ).fetchone()[0] == 5
        unacked = conn.execute("SELECT seq,rid FROM maintenance_fts_delta ORDER BY seq").fetchall()
        assert unacked
        conn.execute(maintenance._FTS_DELTA_PENDING_SQL)
        if action == "reject_marker":
            conn.execute("INSERT INTO maintenance_fts_delta_pending (rid,seq) VALUES (?,?)",
                         (unacked[0][1], unacked[0][0]))
        conn.commit()

    if action == "reject_marker":
        with pytest.raises(maintenance._FtsRebuildDeferred, match="capture triggers changed"):
            store.rebuild_fts_step(max_rows=1, max_ms=5000)
        with store._connection() as conn:
            assert conn.execute("SELECT count(*) FROM maintenance_fts_delta_pending").fetchone()[0] == 1
            assert conn.execute("SELECT generation FROM maintenance_fts_job").fetchone()[0] == before["generation"]
        return
    if action == "retry_downgrade":
        assert store.prepare_fts_downgrade_step(**options)["ready"]
        with store._connection() as conn:
            assert maintenance._fts_pending_delta_schema(conn) is None
            assert maintenance._fts_job(conn) == before
            assert conn.execute("SELECT seq,rid FROM maintenance_fts_delta ORDER BY seq").fetchall() == unacked
        return

    first = store.rebuild_fts_step(max_rows=1, max_ms=5000)
    assert first["job_id"] == job_id and first["progressed"]
    with store._connection() as conn:
        upgraded = maintenance._fts_job(conn)
        assert upgraded["ack"] == before["ack"]
        assert upgraded["generation"] > before["generation"]
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name GLOB 'maintenance_fts_*'"
        ).fetchone()[0] == 7
        assert conn.execute("SELECT seq,rid FROM maintenance_fts_delta ORDER BY seq").fetchall() == unacked
    for _ in range(32):
        step = store.rebuild_fts_step(max_rows=2, max_ms=5000)
        if step["status"] == "complete":
            assert step["job_id"] == job_id
            break
    else:
        pytest.fail("旧任务没有完成增量回放")
    assert [result.id for result in store.search("legacy queue replay")] == ["second"]
