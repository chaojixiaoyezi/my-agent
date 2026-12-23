"""同一投影的公开读入口：只数与真实合成数据直接相关的文件观测和 SQLite 打开。"""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.gateway_parts import runtime_file_retention
from agent_py_agent.agent.io import verified_read_cache
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.io.sqlite_scope import sqlite_owner_lane
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.tests.support.sqlite_cache import isolated_sqlite_cache as isolated_sqlite_cache


def test_no_queries_need_no_stamp(tmp_path, monkeypatch):
    stamp = Mock(wraps=verified_read_cache.projection_file_stamp)
    reader = Mock()
    monkeypatch.setattr(verified_read_cache, "projection_file_stamp", stamp)
    assert verified_read_cache.read_verified_projection_keys(tmp_path / "example.db", iter(()), reader) == {}
    assert stamp.call_count == reader.call_count == 0


@pytest.mark.skipif(os.name == "nt" or os.stat not in os.supports_dir_fd,
                    reason="此计数针对 POSIX 的目录相对 stat")
def test_missing_main_file_needs_only_its_own_stat(tmp_path, monkeypatch):
    name = "missing.db"
    real_stat = os.stat
    leaves = []

    def count_stat(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None:
            leaves.append(path)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", count_stat)
    assert verified_read_cache.projection_file_stamp(tmp_path / name) is None
    assert leaves == [name]


def _build_db(path, label):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE example(label TEXT)")
        db.execute("INSERT INTO example VALUES(?)", (label,))
    path.chmod(0o600)


def _read_label(path):
    with readonly_sqlite_connection(path, blocking=False) as db:
        db.execute("BEGIN")
        return db.execute("SELECT label FROM example").fetchone()[0]


def _track_opens(monkeypatch):
    original, opened = sqlite3.connect, []

    def open_and_count(*args, **kwargs):
        db = original(*args, **kwargs)
        opened.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", open_and_count)
    return opened


@pytest.mark.usefixtures("isolated_sqlite_cache")
def test_three_cold_keys_count_opens_and_close_at_batch_end(tmp_path, monkeypatch):
    db = tmp_path / "example.db"
    _build_db(db, "first")
    with runtime_db_generation_guard(db):
        pass
    opened = _track_opens(monkeypatch)
    values = verified_read_cache.read_verified_projection_keys(db, (1, 2, 3), lambda _key: _read_label(db))
    assert values == {1: "first", 2: "first", 3: "first"}
    assert len(opened) == (1 if os.name == "posix" else 3)
    for db_conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            db_conn.execute("SELECT 1")


@pytest.mark.usefixtures("isolated_sqlite_cache")
def test_legacy_database_without_generation_sidecar_keeps_short_reads(tmp_path, monkeypatch):
    db = tmp_path / "example.db"
    _build_db(db, "legacy")
    opened = _track_opens(monkeypatch)
    assert verified_read_cache.read_verified_projection_keys(db, (1, 2), lambda _key: _read_label(db)) == {
        1: "legacy", 2: "legacy",
    }
    assert len(opened) == 2
    assert not (tmp_path / "example.db.generation.lock").exists()


@pytest.mark.skipif(os.name != "posix", reason="本改动只在 POSIX 给同批查询声明可复用作用域")
@pytest.mark.usefixtures("isolated_sqlite_cache")
def test_existing_owner_lane_retains_its_lease_and_closes_on_exit(tmp_path, monkeypatch):
    db = tmp_path / "example.db"
    _build_db(db, "owner")
    with runtime_db_generation_guard(db):
        pass
    opened = _track_opens(monkeypatch)
    with sqlite_owner_lane(tmp_path):
        for keys in ((1, 2), (3,)):
            assert verified_read_cache.read_verified_projection_keys(db, keys, lambda _key: _read_label(db)) == {
                key: "owner" for key in keys
            }
        assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


@pytest.mark.skipif(os.name == "nt", reason="Windows 不允许对本测试中仍打开的文件执行同样的 POSIX 换名")
@pytest.mark.usefixtures("isolated_sqlite_cache")
def test_replacing_normal_database_between_keys_reopens_for_new_rows(tmp_path, monkeypatch):
    db, staged = tmp_path / "example.db", tmp_path / "next.db"
    _build_db(db, "first")
    _build_db(staged, "next")
    with runtime_db_generation_guard(db):
        pass
    opened = _track_opens(monkeypatch)

    def read(key):
        if key == 2:
            os.replace(staged, db)
        return _read_label(db)

    values = verified_read_cache.read_verified_projection_keys(db, (1, 2, 3), read)
    assert values == {1: "first", 2: "next", 3: "next"}
    assert len(opened) == 2


def test_segment_reader_observes_existing_index_once_before_open(tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    archive.mkdir(mode=0o700)
    (archive / "segments").mkdir(mode=0o700)
    index = archive / runtime_file_retention._INDEX
    _build_db(index, "archived")
    original_stat = Path.lstat
    original_open = runtime_file_retention._archive_index_connection
    observations, before_open = [], []

    def observe(path):
        if path == index:
            observations.append(path)
        return original_stat(path)

    def record_open(*args, **kwargs):
        before_open.append(len(observations))
        return original_open(*args, **kwargs)

    monkeypatch.setattr(Path, "lstat", observe)
    monkeypatch.setattr(runtime_file_retention, "_archive_index_connection", record_open)
    with runtime_file_retention._segment_index(SimpleNamespace(root=tmp_path)) as db:
        assert db.execute("SELECT label FROM example").fetchone() == ("archived",)
    assert before_open == [1]
