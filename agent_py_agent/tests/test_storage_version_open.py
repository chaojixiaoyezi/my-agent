"""Only runtime.db moves to generation 3. Exercise both read-only connection paths."""

import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.contracts.optimization_contracts import (
    StoreSchemaNewerError,
    require_schema_generation,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import ensure_tool_result_blob_schema_generation


def _database(tmp_path, generation):
    db = tmp_path / "runtime.db"
    RuntimeRepository(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO metadata VALUES ('schema_generation', ?)", (str(generation),))
        conn.commit()
    return db


@pytest.mark.parametrize("generation", [2, 3])
def test_supported_generation_preserved_across_all_open_modes(tmp_path, generation):
    db = _database(tmp_path, generation)
    with RuntimeRepository(db).transaction() as writer:
        writer.execute("INSERT INTO metadata VALUES ('other', 'retained')")
        assert not ensure_tool_result_blob_schema_generation(writer)
    for flags in ({"read_only": True}, {"existing_only": True}, {"read_only": True, "existing_only": True}):
        repo = RuntimeRepository(db, **flags)
        for opener in (repo.transaction, repo._runtime_connection):
            with opener() as conn:
                assert conn.execute("SELECT value FROM metadata WHERE key='other'").fetchone()[0] == "retained"
                assert conn.execute("SELECT value FROM metadata WHERE key='schema_generation'").fetchone()[0] == str(generation)


@pytest.mark.parametrize("mode", ["normal", "existing", "read_only_borrow", "read_only_transaction"])
def test_future_generation_fails_before_returning_a_handle(tmp_path, mode):
    db = _database(tmp_path, 4)
    with pytest.raises(StoreSchemaNewerError, match="STORE_SCHEMA_NEWER"):
        repo = RuntimeRepository(db, read_only=mode.startswith("read_only"), existing_only=mode == "existing")
        with repo.transaction() if mode.endswith("transaction") else repo._runtime_connection():
            pytest.fail("unexpected borrow")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT value FROM metadata WHERE key='schema_generation'").fetchone()[0] == "4"


def test_unrelated_storage_contract_did_not_move():
    with pytest.raises(StoreSchemaNewerError):
        require_schema_generation({"schema_generation": 2})
