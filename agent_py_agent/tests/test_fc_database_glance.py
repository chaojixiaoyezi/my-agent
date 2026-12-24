"""借一条停放的数据库连接之前，每一步对这个库只看两眼：库文件一眼，文件夹一眼。旁边的名字没动过就不再一个个看。"""

import os
import sqlite3
import time
from contextlib import closing, contextmanager

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.runtime_db import recovery_guard as guard
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import park_runtime_connections

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX 代次门")


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "owners" / "local" / "ann"
    root.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(cache_freshness, "CACHE_TRUST_AGE_SECONDS", 0.0)  # 刚写过的文件夹不用真等两秒
    return RuntimeRepository(root / "runtime.db")


def _read(repo):
    with repo._runtime_connection() as conn:
        return conn.execute("SELECT count(*) FROM metadata").fetchone()[0]


@contextmanager
def _step():
    with guard.sqlite_wakeup(), park_runtime_connections():
        yield


# 函数用途: 数这段时间里对这个人文件夹里的东西看了几眼。
@pytest.fixture
def looks(home, monkeypatch):
    root, seen = str(home.db_path.parent), []
    for name in ("stat", "lstat", "open"):
        original = getattr(os, name)

        def spy(path, *args, _original=original, _name=name, **options):
            if isinstance(path, (str, os.PathLike)) and os.fspath(path).startswith(root):
                seen.append((_name, os.path.basename(os.fspath(path))))
            return _original(path, *args, **options)

        monkeypatch.setattr(os, name, spy)
    return seen


def test_a_parked_borrow_looks_twice_and_a_second_borrow_not_at_all(home, looks):
    repo = home
    with _step():
        _read(repo)
    with _step():
        _read(repo)  # 这一次把旁边的名字逐个看过，记下文件夹的时间
    looks.clear()
    with _step():
        _read(repo)
        first = list(looks)
        _read(repo)
        assert looks == first, "同一步里第二次借用不该再看"
    assert len(first) == 2, first


@pytest.mark.parametrize("what", ["intent", "salvage", "lock", "database", "second-name"])
def test_a_change_beside_the_database_is_seen_at_the_next_step(home, what):
    repo = home
    path = repo.db_path
    for _ in range(3):
        with _step():
            _read(repo)
    assert path in guard._QUIET_FOLDERS
    lock = path.with_name(path.name + ".generation.lock")
    with guard.sqlite_wakeup():
        before = guard.database_facts(path)
    assert before is not None
    time.sleep(0.02)  # 文件系统的时间一格最多 4 毫秒
    if what == "intent":
        path.with_name(path.name + ".recovery-intent.json").write_text("{}", encoding="utf-8")
    elif what == "salvage":
        path.with_name(path.name + guard.SALVAGE_REQUEST_SUFFIX).write_text("{}", encoding="utf-8")
    elif what == "lock":
        fresh = lock.with_suffix(".fresh")
        fresh.touch(mode=0o600)
        os.replace(fresh, lock)
    elif what == "database":
        fresh = path.with_suffix(".fresh")
        with closing(sqlite3.connect(fresh)) as db:
            db.execute("CREATE TABLE metadata(key TEXT, value TEXT)")
        os.replace(fresh, path)
    else:
        os.link(path, path.parent.parent / "second-name")
    with guard.sqlite_wakeup():
        assert guard.runtime_db_recovery_pending(path) is (what == "intent")
        assert guard.runtime_db_salvage_requested(path) is (what == "salvage")
        after = guard.database_facts(path)
    if what in {"lock", "database"}:
        assert after is not None and after != before
    else:
        assert after == (None if what == "second-name" else before)


def test_a_folder_just_changed_is_not_remembered_as_quiet(home, monkeypatch):
    repo = home
    monkeypatch.setattr(cache_freshness, "CACHE_TRUST_AGE_SECONDS", 60.0)
    for _ in range(3):
        with _step():
            _read(repo)
    assert repo.db_path not in guard._QUIET_FOLDERS


def test_a_bad_answer_is_asked_again_within_the_same_step(home):
    repo = home
    intent = repo.db_path.with_name(repo.db_path.name + ".recovery-intent.json")
    intent.write_text("{}", encoding="utf-8")
    with guard.sqlite_wakeup():
        assert guard.runtime_db_recovery_pending(repo.db_path)
        intent.unlink()
        assert not guard.runtime_db_recovery_pending(repo.db_path)


def test_the_last_closed_connection_takes_its_note_with_it(home):
    repo = home
    for _ in range(3):
        with _step():
            _read(repo)
    assert repo.db_path in guard._QUIET_FOLDERS
    guard.retire_parked_runtime_connections(repo.db_path)
    guard.retire_idle_runtime_connections(repo.db_path)
    assert repo.db_path not in guard._HELD_PATH_COUNTS
    assert repo.db_path not in guard._QUIET_FOLDERS
