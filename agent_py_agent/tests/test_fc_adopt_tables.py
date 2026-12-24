"""自己建表的存储接手旧小库、旧文件：最外层提交以后才算数，才收走旧的；旧的后来又变过就留着再接一遍。"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing

import pytest

from agent_py_agent.agent.user_space import kept_files

NAME = "user_message_dedupe"


@pytest.fixture
def home(tmp_path):
    owner = tmp_path / "owners" / "local" / "main"
    owner.mkdir(parents=True, mode=0o700)
    with kept_files.transaction(owner, scope="user") as conn:
        conn.execute("CREATE TABLE taken(line TEXT PRIMARY KEY)")
    return owner


class _Store:
    def __init__(self, home):
        self.home, self.path, self.calls = home, home / "older.txt", 0

    def install(self, conn, first, older):
        self.calls += 1
        body = older.read(self.path)
        for line in (body or b"").decode().split():
            conn.execute("INSERT OR IGNORE INTO taken VALUES (?)", (line,))

    def ready(self, **options):
        return kept_files.adopt_tables(self.home, NAME, found=self.path.exists, install=self.install, **options)

    def lines(self):
        with kept_files.read_connection(self.home, scope="user") as conn:
            return sorted(row[0] for row in conn.execute("SELECT line FROM taken"))


def test_older_file_goes_after_the_outer_commit_and_only_once(home):
    store = _Store(home)
    store.path.write_text("one two")
    with kept_files.transaction(home, scope="user"):
        assert store.ready() and store.ready()
        assert store.path.exists() and not kept_files.is_name_marked(home, "other")
    assert not store.path.exists()
    assert store.lines() == ["one", "two"]
    assert store.ready() and store.calls == 1


def test_rollback_of_the_outer_transaction_keeps_the_older_file(home):
    store = _Store(home)
    store.path.write_text("one")
    with pytest.raises(RuntimeError, match="question failed"), kept_files.transaction(home, scope="user"):
        store.ready()
        raise RuntimeError("question failed")
    assert store.path.read_text() == "one"
    assert store.lines() == [] and not kept_files.is_name_marked(home, NAME)
    assert store.ready() and store.lines() == ["one"] and not store.path.exists()


def test_older_file_written_after_it_was_read_is_taken_over_again(home):
    store = _Store(home)
    store.path.write_text("one")
    with kept_files.transaction(home, scope="user"):
        store.ready()
        store.path.write_text("one two")
    assert store.path.exists()
    assert store.ready()
    assert store.lines() == ["one", "two"] and not store.path.exists()


def test_reading_a_person_without_older_files_writes_no_mark(home):
    store = _Store(home)
    assert store.ready(for_write=False) and store.calls == 0
    assert not kept_files.is_name_marked(home, NAME)
    assert store.ready() and kept_files.is_name_marked(home, NAME)


def test_process_that_does_not_write_never_takes_over(home):
    store = _Store(home)
    store.path.write_text("one")
    with kept_files.writable_process_scope(False):
        assert store.ready() is False
    assert store.path.exists() and store.calls == 0


def test_older_database_goes_with_its_side_files_unless_somebody_wrote_to_it(home):
    path = home / ".older.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE lines(line TEXT)")
        conn.execute("INSERT INTO lines VALUES ('one')")
    os.utime(path, ns=(1, 1))  # 上次写它是很久以前；测试里前后两次写会落在同一个时钟刻度内
    older = kept_files.OlderFiles()
    with older.database(path) as conn:
        assert conn.execute("SELECT line FROM lines").fetchall() == [("one",)]
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO lines VALUES ('two')")
    assert older.retire() is False and path.exists()

    older = kept_files.OlderFiles()
    with older.database(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM lines").fetchone() == (2,)
    assert older.retire() is True
    assert [item.name for item in home.iterdir() if item.name.startswith(".older")] == []


def test_looking_waits_while_somebody_else_closes_the_database(home):
    kept_files.close_connections(home, scope="user")
    other = sqlite3.connect(kept_files.db_path_for_root(home, "user"), check_same_thread=False)
    other.execute("PRAGMA locking_mode=EXCLUSIVE")
    other.execute("BEGIN IMMEDIATE")
    closing_soon = threading.Timer(0.2, other.close)
    closing_soon.start()
    assert kept_files.is_name_marked(home, NAME) is False
    closing_soon.join()
