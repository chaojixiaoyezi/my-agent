"""同一线程对同一个个人库只开一笔写事务：账目入口和小文件入口谁在外层都一样。"""
from __future__ import annotations

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress

import pytest

from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.io.sqlite_pool import SQLITE_POOL_IDLE_TIMEOUT_SECONDS
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.memory_archive.tokens import _ensure_token_turns_active
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import (
    park_runtime_connections,
    parked_runtime_connection_reuse,
    runtime_db_path,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_json
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)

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


@pytest.fixture
def opened(monkeypatch):
    native, paths = sqlite3.connect, []

    def connect(database, *args, **options):
        paths.append(str(database))
        return native(database, *args, **options)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return paths


def _in_thread(work):
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(work).result(timeout=30)


def test_connection_left_by_a_question_serves_every_other_thread(tmp_path, opened, isolated_sqlite_cache):
    repo = _repo(tmp_path)
    opened.clear()
    with parked_runtime_connection_reuse():
        with repo.transaction() as conn:
            _mark(conn, "question")
        assert _marks(repo) == {"joined.question": "1"}
    assert len(opened) == 1

    def other_thread():
        with repo.transaction() as conn:
            _mark(conn, "sweep")
        return _marks(repo)

    assert _in_thread(other_thread) == {"joined.question": "1", "joined.sweep": "1"}
    assert len(opened) == 1


def test_background_look_at_a_cold_person_leaves_nothing_open(tmp_path, opened, isolated_sqlite_cache):
    repo = _repo(tmp_path)
    opened.clear()
    _in_thread(lambda: _marks(repo))
    assert len(opened) == 1 and not recovery_guard.parked_runtime_connections_present()


def test_background_looks_do_not_keep_a_connection_alive(tmp_path, opened, isolated_sqlite_cache, monkeypatch):
    repo = _repo(tmp_path)
    clock = [time.monotonic()]
    monkeypatch.setattr(recovery_guard.time, "monotonic", lambda: clock[0])
    with park_runtime_connections():
        _marks(repo)
    opened.clear()
    for _ in range(3):
        clock[0] += SQLITE_POOL_IDLE_TIMEOUT_SECONDS / 4
        _in_thread(lambda: _marks(repo))
    assert opened == []
    clock[0] += SQLITE_POOL_IDLE_TIMEOUT_SECONDS / 4 + 1  # 四个四分之一加起来有舍入误差，正好卡在时限上时有时无
    _in_thread(lambda: _marks(repo))
    assert len(opened) == 1 and not recovery_guard.parked_runtime_connections_present()


def _readonly_look_spoiled_at_exit(monkeypatch):
    real = kept_files._user_repo

    class Spoiled:
        @contextmanager
        def _runtime_connection(self, **_options):
            yield sqlite3.connect(":memory:")
            raise ProjectionReadUnavailableError("readonly SQLite cold snapshot changed", retryable=True)

    monkeypatch.setattr(kept_files, "_user_repo", lambda root, *, writable: real(root, writable=True) if writable else Spoiled())


def _switched_person(tmp_path):
    owner = tmp_path / "owners" / "local" / "main"
    path = owner.joinpath(*THREAD)
    path.parent.mkdir(parents=True, mode=0o700)
    kept_files.write(path, b'{"n": 1}')
    kept_files.close_connections()
    return owner


def test_look_spoiled_by_another_process_is_asked_again_by_a_writing_process(tmp_path, monkeypatch):
    owner = _switched_person(tmp_path)
    _readonly_look_spoiled_at_exit(monkeypatch)
    assert kept_files.is_name_marked(owner, kept_files.resolve_kept_path(owner.joinpath(*THREAD)).family.name) is True


def test_look_spoiled_by_another_process_is_reported_by_a_reading_process(tmp_path, monkeypatch):
    owner = _switched_person(tmp_path)
    _readonly_look_spoiled_at_exit(monkeypatch)
    with kept_files.writable_process_scope(False), pytest.raises(ProjectionReadUnavailableError):
        kept_files.is_name_marked(owner, kept_files.resolve_kept_path(owner.joinpath(*THREAD)).family.name)


def test_mark_seen_in_a_transaction_that_rolls_back_is_forgotten(home):
    name = "joined.test"
    with pytest.raises(RuntimeError, match="stop"), kept_files.transaction(home, scope="user") as conn:
        conn.execute("INSERT INTO kept_families(family, enabled, changes) VALUES (?, 1, 0)", (name,))
        assert kept_files.is_name_marked(home, name) is True
        raise RuntimeError("stop")
    assert kept_files.is_name_marked(home, name) is False


def test_old_token_ledger_stays_until_the_outermost_transaction_commits(home):
    directory = home / "memory_archive" / "tokens"
    directory.mkdir(parents=True, mode=0o700)
    old = directory / "session-a.sqlite3"
    with closing(sqlite3.connect(old)) as conn, conn:
        conn.execute("CREATE TABLE token_turns(ordinal INTEGER PRIMARY KEY, turn_id TEXT, turn_total TEXT, payload TEXT)")
        conn.execute("CREATE TABLE token_summary(turn_count INTEGER, cumulative_tokens TEXT, created_at TEXT)")
        conn.execute("INSERT INTO token_turns VALUES (1, 't1', '7', ?)", (json.dumps({"turn_id": "t1", "turn_total": 7}),))
        conn.execute("INSERT INTO token_summary VALUES (1, '7', '2026-12-01T00:00:00+00:00')")
        conn.execute("PRAGMA user_version=1")
    arguments = (home, "memory_archive/tokens", directory)
    with pytest.raises(RuntimeError, match="stop"), kept_files.transaction(home, scope="user"):
        _ensure_token_turns_active(*arguments)
        raise RuntimeError("stop")
    assert old.exists()
    with kept_files.transaction(home, scope="user"):
        _ensure_token_turns_active(*arguments)
        assert old.exists()
    assert not old.exists()
    with kept_files.read_connection(home, scope="user") as conn:
        assert [tuple(row) for row in conn.execute("SELECT session_id, turn_id FROM tok_turns")] == [("session-a", "t1")]


@pytest.mark.parametrize("inner", ["small file", "ledger", "ledger inside a small file"])
def test_transaction_undone_by_sqlite_is_never_reported_as_saved(home, inner):
    repo, path, followups = _repo(home), _thread(home), []
    outer = kept_files.transaction(home, scope="user") if inner.endswith("small file") else repo.transaction()
    nested = repo.transaction if inner.startswith("ledger") else lambda: kept_files.transaction(home, scope="user")
    with pytest.raises(sqlite3.OperationalError, match="full"), outer as conn:
        kept_files.write(path, b'{"n": 1}')
        kept_files.after_commit(home, lambda: followups.append(1), scope="user")
        with suppress(sqlite3.OperationalError), nested() as joined:  # 中间有人把错误咽下了
            _mark(joined, "one")
            conn.rollback()
            raise sqlite3.OperationalError("database or disk is full")
        _mark(conn, "two")
    assert not followups and not kept_files.exists(path) and _marks(repo) == {}
    with repo.transaction() as conn:
        _mark(conn, "three")
    assert _marks(repo) == {"joined.three": "1"}


def test_gateway_transaction_undone_by_sqlite_is_never_reported_as_saved(tmp_path):
    root, followups = tmp_path / "gateway", []
    root.mkdir(mode=0o700)
    kept_files.enable_gateway_on_startup(root)
    path = gateway_paths_from_root(root).inbox / "req-1.json"
    with pytest.raises(sqlite3.OperationalError, match="full"), kept_files.transaction(root) as conn:
        kept_files.write(path, b'{"id": "req-1"}')
        kept_files.after_commit(root, lambda: followups.append(1))
        with suppress(sqlite3.OperationalError), kept_files.transaction(root):
            conn.rollback()
            raise sqlite3.OperationalError("database or disk is full")
    assert not followups and not kept_files.exists(path)
    kept_files.write(path, b'{"id": "req-1"}')
    assert kept_files.exists(path)
