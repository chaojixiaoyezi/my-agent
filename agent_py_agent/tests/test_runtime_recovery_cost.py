"""恢复只为已报出的损坏取证，平时仍由 SQLite 原生解码。"""
from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager

import pytest

from agent_py_agent.agent.runtime_db import salvage, schema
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


def _events(db, n):
    repo = RuntimeRepository(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<?)
                     INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at)
                     SELECT printf('event-%07d',i),'created','attempt','run',i FROM n""", (n,))
        conn.commit()
    return repo


def _count_checks(monkeypatch):
    counts = {"quick": 0, "events": 0}
    connect = salvage._recovery_connection

    def count(cursor, row):
        if cursor.description[0][0] == "quick_check":
            counts["quick"] += 1
        if len(row) > 1 and cursor.description[1][0] == "event_id":
            counts["events"] += 1
        return row

    @contextmanager
    def measured(db, *, read_only=True):
        with connect(db, read_only=read_only) as conn:
            conn.row_factory = count
            yield conn

    monkeypatch.setattr(salvage, "_recovery_connection", measured)
    return counts


@pytest.mark.parametrize("n", [4500, 45000])
def test_structural_report_ends_with_a_good_quick_check(tmp_path, monkeypatch, n):
    db = tmp_path / "runtime.db"
    _events(db, n)
    counts = _count_checks(monkeypatch)
    damage = sqlite3.DatabaseError()
    damage.sqlite_errorcode, damage.sqlite_errorname = sqlite3.SQLITE_CORRUPT, "SQLITE_CORRUPT"
    schema.note_runtime_db_corruption(db, damage)
    assert salvage.heal_runtime_db_at_startup(db) is None
    assert counts == {"quick": 1, "events": 0}


def test_text_report_survives_a_failed_repair_and_stops_at_first_bad_value(tmp_path, monkeypatch):
    db = tmp_path / "runtime.db"
    repo = _events(db, 4500)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE runtime_events SET payload_json=CAST(x'ff' AS TEXT) WHERE seq IN (19,3500)")
        conn.commit()

    def interrupted(source, target, *, batch_rows, read_from):
        raise ValueError("候选未能建成")

    counts = _count_checks(monkeypatch)
    with monkeypatch.context() as fault:
        fault.setattr(salvage, "salvage_runtime_db", interrupted)
        with pytest.raises(sqlite3.OperationalError) as met, repo._runtime_connection() as conn:
            conn.execute("SELECT payload_json FROM runtime_events WHERE seq=19").fetchone()
    assert met.value.runtime_db_recovery["status"] == "requires_recovery"
    assert counts == {"quick": 1, "events": 18}
    assert salvage.heal_runtime_db_at_startup(db) is not None
    assert counts["events"] == 18 * 3  # 重新开工、发布前各核对一次。
    with closing(sqlite3.connect(db)) as conn:
        assert len(conn.execute("SELECT payload_json FROM runtime_events").fetchall()) == 4498


@pytest.mark.parametrize("without_rowid", [False, True])
def test_old_columns_outside_the_target_are_not_decoded_during_rescue(tmp_path, without_rowid):
    source = tmp_path / "original.db"
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("CREATE TABLE notices(k TEXT PRIMARY KEY,old TEXT,body TEXT)" + (" WITHOUT ROWID" if without_rowid else ""))
        conn.execute("""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<4500)
                     INSERT INTO notices SELECT printf('n-%04d',i),CAST(x'ff' AS TEXT),'原文' FROM n""")
        conn.commit()
    with closing(sqlite3.connect((tmp_path / "target.db").as_uri(), uri=True)) as conn:
        conn.execute("CREATE TABLE notices(k TEXT PRIMARY KEY,body TEXT)")
        conn.execute("ATTACH DATABASE ? AS src", (source.as_uri() + "?mode=ro",))
        assert salvage._copy_readable_rows(conn, "notices") == 4500
        assert conn.execute("SELECT count(*) FROM notices WHERE body='原文'").fetchone() == (4500,)
