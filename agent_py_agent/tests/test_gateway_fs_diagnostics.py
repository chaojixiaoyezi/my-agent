"""采样与 chunk 只用当前测试的临时文件，不依赖 Gateway 进程。"""

from __future__ import annotations

import os
from contextlib import ExitStack

from agent_py_agent.agent.io import sqlite_pool


def test_budget_resolves_only_unmatched_database_labels(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    database = str(root / "data.sqlite")
    alternate = str(root) + os.sep + "." + os.sep + "other.sqlite"
    names = ["data.sqlite", "data.sqlite", "other.sqlite", "data.sqlite-wal",
             "data.sqlite-shm", "data.generation.lock", "notes"]
    by_db = {database: {"idle": 1, "in_use": 1}, alternate: {"idle": 0, "in_use": 1}}
    monkeypatch.setattr(sqlite_pool, "held_connections_by_db", lambda: by_db)
    monkeypatch.setattr(sqlite_pool, "_external_pools", lambda: ())
    with ExitStack() as files:
        opened = {files.enter_context((root / name).open("ab")).fileno(): str(root / name) for name in names}
        monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: list(opened))
        monkeypatch.setattr(sqlite_pool, "_fd_path", opened.__getitem__)
        resolved = []
        realpath = os.path.realpath

        def resolve(path, **kwargs):
            resolved.append(path)
            return realpath(path, **kwargs)

        monkeypatch.setattr(os.path, "realpath", resolve)
        snapshot = sqlite_pool.connection_budget_snapshot()
        assert snapshot["sqlite"]["by_db"] == by_db
        assert snapshot["fds"]["by_kind"] == {
            "sqlite_db": 3, "sqlite_wal": 1, "sqlite_shm": 1, "sqlite_guard": 1, "file": 1,
        }
        assert resolved == [alternate]
        del by_db[alternate]
        following = sqlite_pool.connection_budget_snapshot()["fds"]["by_kind"]
        assert following["sqlite_db"] == 2 and following["file"] == 2
        assert resolved == [alternate]


def test_budget_without_fd_listing_does_not_walk_database_paths(tmp_path, monkeypatch):
    by_db = {str(tmp_path / "sample.sqlite"): {"idle": 1, "in_use": 0}}
    monkeypatch.setattr(sqlite_pool, "held_connections_by_db", lambda: by_db)
    monkeypatch.setattr(sqlite_pool, "_external_pools", lambda: ())
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: None)
    paths = []
    realpath = os.path.realpath
    monkeypatch.setattr(os.path, "realpath", lambda path, **kw: paths.append(path) or realpath(path, **kw))
    snapshot = sqlite_pool.connection_budget_snapshot()
    assert snapshot["fds"]["total"] is None
    assert paths == []
