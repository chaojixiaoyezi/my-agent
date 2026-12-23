"""同一线程对同一个个人库只开一笔写事务：账目入口和小文件入口谁在外层都一样。"""
from __future__ import annotations

import sqlite3
import time

import pytest

from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_json

THREAD = ("conversations", "threads", "thread-a.json")


@pytest.fixture(params=[False, True], ids=["short", "scoped"])
def home(tmp_path, request):
    owner = tmp_path / "owners" / "local" / "main"
    owner.mkdir(parents=True, mode=0o700)
    with sqlite_connection_scope(request.param):
        yield owner


def _repo(home):
    return RuntimeRepository(runtime_db_path(home))


def _thread(home):
    path = home.joinpath(*THREAD)
    assert kept_files.active_ref(path) is not None
    return path


def _marks(repo):
    with repo._runtime_connection() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM metadata WHERE key LIKE 'joined.%'")}


def _mark(conn, name, value="1"):
    conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (f"joined.{name}", value))


def test_small_file_written_inside_an_open_ledger_transaction(home):
    repo, path = _repo(home), _thread(home)
    started = time.monotonic()
    with repo.recovery_claim_scope("task-1"):
        kept_files.write(path, b'{"n": 1}')
        assert kept_files.read(path) == b'{"n": 1}'
    assert time.monotonic() - started < 5
    assert kept_json(path) == {"n": 1}


def test_failed_ledger_transaction_takes_the_small_file_and_its_followups_back(home):
    repo, path, done = _repo(home), _thread(home), []
    with pytest.raises(RuntimeError, match="boom"):
        with repo.transaction() as conn:
            _mark(conn, "outer")
            kept_files.write(path, b"{}")
            kept_files.after_commit(home, lambda: done.append("late"), scope="user")
            raise RuntimeError("boom")
    assert not kept_files.exists(path) and _marks(repo) == {} and done == []


def test_followups_run_once_after_the_outermost_commit(home):
    repo, path, seen = _repo(home), _thread(home), []
    with repo.transaction() as conn:
        _mark(conn, "outer")
        with kept_files.transaction(home, scope="user"):
            kept_files.write(path, b"{}")
            kept_files.after_commit(home, lambda: seen.append(_marks(repo)), scope="user")
        assert seen == []
    assert seen == [{"joined.outer": "1"}]


def test_inner_ledger_transaction_rolls_back_only_its_own_part(home):
    repo, other, seen = _repo(home), _repo(home), []
    with kept_files.transaction(home, scope="user"):
        kept_files.write(_thread(home), b"{}")
        with pytest.raises(ValueError, match="inner"):
            with other.transaction() as conn:
                _mark(conn, "lost")
                kept_files.after_commit(home, lambda: seen.append("lost"), scope="user")
                raise ValueError("inner")
        with other.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _mark(conn, "kept")
            kept_files.after_commit(home, lambda: seen.append("kept"), scope="user")
        with other._runtime_connection() as conn:
            conn.row_factory = None
            _mark(conn, "forgotten")
        with other._runtime_connection() as conn:
            _mark(conn, "committed")
            conn.commit()
    assert kept_files.exists(_thread(home))
    assert set(_marks(repo)) == {"joined.kept", "joined.committed"} and seen == ["kept"]


def test_reads_inside_the_transaction_see_its_changes_and_return_named_rows(home):
    repo = _repo(home)
    with repo.transaction() as conn:
        conn.row_factory = None
        _mark(conn, "outer")
        assert _marks(repo) == {"joined.outer": "1"}
        with repo._runtime_read_snapshot() as snapshot:
            assert snapshot.execute("SELECT value FROM metadata WHERE key='joined.outer'").fetchone()["value"] == "1"
        assert conn.execute("SELECT 1").fetchone() == (1,)
    assert _marks(repo) == {"joined.outer": "1"}


def test_write_inside_a_snapshot_of_a_transaction_that_only_read_so_far_is_kept(home):
    repo, path = _repo(home), _thread(home)
    with repo.transaction() as conn:
        conn.execute("SELECT 1").fetchone()
        with repo._runtime_read_snapshot():
            kept_files.write(path, b"{}")
    assert kept_files.exists(path)


def test_explicit_rollback_forgets_the_followups_and_later_work_commits(home):
    repo, seen = _repo(home), []
    with repo.transaction() as conn:
        _mark(conn, "first")
        kept_files.after_commit(home, lambda: seen.append("first"), scope="user")
        conn.rollback()
        _mark(conn, "second")
        kept_files.after_commit(home, lambda: seen.append("second"), scope="user")
    assert _marks(repo) == {"joined.second": "1"} and seen == ["second"]


def test_another_connection_does_not_see_the_open_transaction(home):
    repo = _repo(home)
    with repo.transaction() as conn:
        _mark(conn, "outer")
        reader = sqlite3.connect(f"file:{runtime_db_path(home)}?mode=ro", uri=True)
        try:
            assert reader.execute("SELECT COUNT(*) FROM metadata WHERE key='joined.outer'").fetchone() == (0,)
        finally:
            reader.close()
    assert _marks(repo) == {"joined.outer": "1"}
