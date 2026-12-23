"""按物理连接、文件观测和代次门的实际结果验证只读租期。"""

import os
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.io import readonly_sqlite as reader
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db import recovery_guard as guard
from agent_py_agent.tests.support.sqlite_cache import isolated_sqlite_cache as isolated_sqlite_cache

pytestmark = [pytest.mark.skipif(os.name != "posix", reason="POSIX 只读复用"),
              pytest.mark.usefixtures("isolated_sqlite_cache")]


def _create(path, version):
    with guard.runtime_db_generation_guard(path), closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA user_version={version}")


@pytest.fixture(params=["local/main", "feishu/scoped"])
def database(tmp_path, request):
    path = tmp_path / request.param / "data" / "projection.sqlite3"
    path.parent.mkdir(mode=0o700, parents=True)
    _create(path, 1)
    return path


def _read(path):
    with reader.readonly_sqlite_connection(path) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def test_one_chain_verification_and_two_main_stats_per_reuse(database, monkeypatch):
    observed, levels, opens = [], [], []
    original_stat, original_level, connect = os.stat, reader._chain_level_stat, sqlite3.connect

    def observe(path, *, dir_fd=None, follow_symlinks=True):
        observed.append((path, follow_symlinks))
        return original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def level(directory, parent_fd):
        levels.append(directory)
        return original_level(directory, parent_fd)

    def opening(uri, **options):
        opens.append(uri)
        return connect(uri, **options)

    monkeypatch.setattr(reader, "_chain_level_stat", level)
    monkeypatch.setattr(sqlite3, "connect", opening)
    with sqlite_connection_scope(True):
        assert _read(database) == 1
        assert len(levels) == len(database.parent.parts)
        monkeypatch.setattr(os, "stat", observe)
        assert _read(database) == 1
        assert len(opens) == 1
        assert [item for item in observed if item[0] == database] == [(database, False)] * 2
        assert len(observed) <= 3
        assert len(levels) == len(database.parent.parts)


def test_replace_and_link_back_to_moved_directory(database):
    replacement = database.with_suffix(".new")
    _create(replacement, 2)
    with sqlite_connection_scope(True):
        assert _read(database) == 1
        os.replace(replacement, database)
        assert _read(database) == 2
        parent = database.parent.parent
        moved = parent.rename(parent.with_name("moved"))
        parent.symlink_to(moved, target_is_directory=True)
        with pytest.raises(reader.ProjectionReadUnavailableError):
            _read(database)
