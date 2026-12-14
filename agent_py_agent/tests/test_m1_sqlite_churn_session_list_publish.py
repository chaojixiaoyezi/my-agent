"""M1 SQLite churn: a thread-list publish inside the caller's own connection scope opens the projection once."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections


@pytest.fixture
def isolated_sqlite_cache(monkeypatch):
    # 同一 CI 分片的其他用例可占满进程缓存；用独立的真实账本，只看本用例自己的打开次数。
    registry, capacity = sqlite_pool._Registry(), sqlite_pool._CapacityLedger()
    with monkeypatch.context() as isolated:
        isolated.setattr(sqlite_pool, "_REGISTRY", registry)
        isolated.setattr(sqlite_pool, "_CAPACITY", capacity)
        try:
            yield
        finally:
            registry.retire_idle(float("inf"))
            for path in tuple(capacity.cached):
                retire_parked_runtime_connections(path)
            assert not registry.entries and not registry.idle_lru and not capacity.by_type


def _write_thread(path: Path, updated_at: float) -> None:
    path.write_text(json.dumps({"owner_id": "owner-a", "updated_at": updated_at, "pad": "x" * int(updated_at)}),
                    encoding="utf-8")


def _reader(path: Path):
    return json.loads(path.read_text(encoding="utf-8")), None


def _projection_state(index: SessionListIndex, relative: str):
    with closing(sqlite3.connect(index.path.as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT sort_at, filter_key FROM entries WHERE path=?", (relative,)).fetchone()
        revision = conn.execute("SELECT value FROM meta WHERE key='revision'").fetchone()
    return row, revision[0] if revision else None


@pytest.fixture
def thread_index(tmp_path, isolated_sqlite_cache):
    root = tmp_path / "threads"
    root.mkdir()
    path = root / "t1.json"
    _write_thread(path, 1.0)
    index = SessionListIndex(root, kind="thread", reader=_reader)
    index.publish(path)
    return index, path


def _count_projection_opens(monkeypatch, index: SessionListIndex) -> list[str]:
    opened: list[str] = []
    real_connect = sqlite3.connect

    def counting_connect(database, *args, **kwargs):
        if index.path.name in str(database):
            opened.append(str(database))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    return opened


# 函数用途: 请求作用域内发布一条已变化的线程，只打开一次列表投影库，并且照常写入新的排序列与版本。
def test_scoped_publish_of_changed_thread_opens_projection_once(thread_index, monkeypatch):
    index, path = thread_index
    _, revision_before = _projection_state(index, "t1.json")
    _write_thread(path, 22.0)
    opened = _count_projection_opens(monkeypatch, index)
    with sqlite_connection_scope(True):
        index.publish(path)
    monkeypatch.undo()
    assert len(opened) == 1, opened
    row, revision_after = _projection_state(index, "t1.json")
    assert row == (22.0, "owner-a")
    assert int(revision_after) == int(revision_before) + 1


# 函数用途: 请求作用域内发布一条未变化的线程，仍只打开一次库，且不做任何写入。
def test_scoped_publish_of_unchanged_thread_stays_single_open_and_write_free(thread_index, monkeypatch):
    index, path = thread_index
    before = _projection_state(index, "t1.json")
    opened = _count_projection_opens(monkeypatch, index)
    with sqlite_connection_scope(True):
        index.publish(path)
    monkeypatch.undo()
    assert len(opened) == 1, opened
    assert _projection_state(index, "t1.json") == before


# 函数用途: 没有自有作用域时保留原只读快路：未变化只开只读连接且不写，已变化先只读核对再开写连接。
def test_unscoped_publish_keeps_readonly_fast_path(thread_index, monkeypatch):
    index, path = thread_index
    before = _projection_state(index, "t1.json")
    opened = _count_projection_opens(monkeypatch, index)
    index.publish(path)
    assert len(opened) == 1 and "mode=ro" in opened[0], opened
    assert _projection_state(index, "t1.json") == before
    _write_thread(path, 33.0)
    opened.clear()
    index.publish(path)
    monkeypatch.undo()
    assert len(opened) == 2 and "mode=ro" in opened[0] and "mode=rw" in opened[1], opened
    assert _projection_state(index, "t1.json")[0] == (33.0, "owner-a")
