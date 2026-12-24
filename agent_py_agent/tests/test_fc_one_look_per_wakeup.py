"""一次唤醒里同一个库文件只看一眼；换了库、等过模型或发表过恢复意图以后必须重新看。"""
import os
import shutil

import pytest

from agent_py_agent.agent.io.sqlite_scope import (
    release_idle_scope_connections,
    sqlite_connection_scope,
)
from agent_py_agent.agent.runtime_db import recovery_guard as guard
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


@pytest.fixture
def looks(monkeypatch):
    seen, real = [], os.lstat

    def counted(path, *args, **kwargs):
        if str(path).endswith((".db", ".generation.lock")):
            seen.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", counted)
    return seen


@pytest.fixture
def repo(tmp_path):
    return RuntimeRepository(tmp_path / "owner" / "runtime.db")


def test_second_transaction_of_one_wakeup_does_not_look_at_the_files_again(repo, looks):
    with sqlite_connection_scope(True):
        with repo.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('one', '1')")
        looks.clear()
        with repo.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('two', '2')")
        assert looks == []
    with sqlite_connection_scope(True):
        looks.clear()
        with repo.transaction() as conn:
            assert conn.execute("SELECT count(*) FROM metadata WHERE key IN ('one', 'two')").fetchone()[0] == 2
        assert looks


def test_a_wait_ends_what_the_wakeup_knew(repo, looks):
    with sqlite_connection_scope(True):
        with repo.transaction():
            pass
        release_idle_scope_connections()
        looks.clear()
        with repo.transaction():
            pass
        assert looks


def test_the_next_wakeup_sees_a_replaced_database(repo, tmp_path):
    with sqlite_connection_scope(True), repo.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('mark', 'old')")
    before = guard.file_identity_this_wakeup(repo.db_path)
    guard.retire_parked_runtime_connections(repo.db_path)
    shutil.move(repo.db_path, tmp_path / "retired.db")
    with sqlite_connection_scope(True):
        with repo.transaction() as conn:
            assert conn.execute("SELECT count(*) FROM metadata WHERE key='mark'").fetchone()[0] == 0
        assert guard.file_identity_this_wakeup(repo.db_path) != before


def test_a_published_recovery_intent_makes_the_same_wakeup_look_again(repo, looks, monkeypatch):
    with guard.sqlite_wakeup():
        first = guard.file_identity_this_wakeup(repo.db_path)
        looks.clear()
        assert guard.file_identity_this_wakeup(repo.db_path) == first and looks == []
        monkeypatch.setattr(guard, "_INTENT_REVISION", object())
        assert guard.file_identity_this_wakeup(repo.db_path) == first and looks == [str(repo.db_path)]
