"""恢复只为已报出的损坏取证，平时仍由 SQLite 原生解码。"""
from __future__ import annotations

import sqlite3

import pytest

from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


@pytest.mark.parametrize("n", [4500, 45000])
def test_plain_text_reads_do_not_cross_python_per_value(tmp_path, n, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    connect, calls = repo._runtime_connect, 0

    def instrument():
        conn = connect()
        factory = conn.text_factory

        def counted(raw):
            nonlocal calls
            calls += 1
            return factory(raw)

        if factory is not str:
            conn.text_factory = counted
        return conn

    monkeypatch.setattr(repo, "_runtime_connect", instrument)
    with repo._runtime_connection() as conn:
        rows = conn.execute("""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<?)
                            SELECT printf('值%d',i) FROM n""", (n,)).fetchall()
        assert len(rows) == n and rows[-1][0] == f"值{n}"
        assert calls == 0 and conn.text_factory is str


def test_other_sqlite_errors_never_request_replacement(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    with pytest.raises(sqlite3.OperationalError) as missing, repo._runtime_connection() as conn:
        conn.execute("SELECT * FROM missing_table")
    assert missing.value.sqlite_errorcode == sqlite3.SQLITE_ERROR
    assert not hasattr(missing.value, "runtime_db_recovery")
    with pytest.raises(sqlite3.OperationalError) as other, repo._runtime_connection():
        raise sqlite3.OperationalError("no such column")
    assert not hasattr(other.value, "runtime_db_recovery")
