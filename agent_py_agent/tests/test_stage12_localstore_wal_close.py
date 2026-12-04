import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.local_storage.schema import _local_schema_fingerprint
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.runtime_db.recovery_guard import suppress_close_checkpoint

_CLOSE_CONFIGURATION = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)


@pytest.mark.skipif(_CLOSE_CONFIGURATION is None or not hasattr(sqlite3.Connection, "getconfig"),
                    reason="SQLite connection close configuration is unavailable")
@pytest.mark.parametrize("existing", [False, True])
def test_localstore_close_preserves_wal_until_explicit_checkpoint(tmp_path, existing):
    path = tmp_path / "local.db"
    wal = path.with_name(path.name + "-wal")
    if existing:
        store = LocalStore(path)
        with store._connection() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        with closing(sqlite3.connect(path)) as writer:
            suppress_close_checkpoint(writer)
            writer.execute("UPDATE metadata SET value='older' WHERE key='sqlite_schema_fingerprint'")
            writer.execute("INSERT INTO metadata(key,value) VALUES('existing_wal_commit','retained')")
            writer.commit()

    store = LocalStore(path)
    assert wal.stat().st_size > 32
    with store._passive_connection() as conn:
        assert conn.execute(
            "SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'"
        ).fetchone()[0] == _local_schema_fingerprint(True)
        if existing:
            assert conn.execute(
                "SELECT value FROM metadata WHERE key='existing_wal_commit'"
            ).fetchone()[0] == "retained"

    assert wal.stat().st_size > 32
    with closing(sqlite3.connect(":memory:")) as native:
        native_threshold = native.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
    with store._connection() as conn:
        assert conn.getconfig(_CLOSE_CONFIGURATION)
        assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == native_threshold
        busy, frames, copied = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        assert busy == 0 and frames > 0 and frames == copied
        assert tuple(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()) == (0, 0, 0)
    assert not wal.exists() or wal.stat().st_size == 0
    assert LocalStore(path).fts_available


def test_localstore_close_keeps_native_fallback_without_configuration(tmp_path, monkeypatch):
    monkeypatch.delattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", raising=False)
    path = tmp_path / "local.db"
    wal = path.with_name(path.name + "-wal")
    store = LocalStore(path)
    store.record_event("test_commit")
    assert not wal.exists() or wal.stat().st_size == 0
    with LocalStore(path)._passive_connection() as conn:
        assert conn.execute("SELECT event_type FROM events").fetchone()[0] == "test_commit"
