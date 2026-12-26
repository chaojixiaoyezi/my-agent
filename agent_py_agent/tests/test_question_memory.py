"""三次召回共用物理连接，每次核验各自的快照和删除屏障。"""
import sqlite3

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
from agent_py_agent.tests.test_hist_ask_b import _project_history


@pytest.mark.parametrize("n", [2000, 20000])
def test_recall_read_connections(tmp_path, monkeypatch, n):
    path = tmp_path / "library" / "memory.jsonl"
    index = _project_history(path.parent, n)
    memory = JsonlMemory(path)
    scopes = frozenset({("project", "project:earlier")})
    barrier = index.store.tombstones.index
    assert barrier.path.is_file()
    opened = {index.path: [], barrier.path: []}
    connect = sqlite_pool.open_budgeted_sqlite

    def counted(file, *args, **kwargs):
        db = connect(file, *args, **kwargs)
        if file in opened:
            opened[file].append(db)
        return db

    def allowed(record):
        return record.attributes["scope_key"] == "project:earlier"

    with step_looks.one_step(), monkeypatch.context() as watch:
        watch.setattr(sqlite_pool, "open_budgeted_sqlite", counted)
        hits = memory.search_scoped_lexical_candidates("earlier", 8, allowed, scopes=scopes)
        assert hits and memory.search_scoped_lexical_candidates("故乡", 8, allowed, scopes=scopes)
        assert memory.confirm_scoped_access(hits, allowed) == hits
        counts = [len(calls) for calls in opened.values()]
        print("connections", n, counts)
        assert counts == [1, 1]
        assert all(not db.in_transaction for calls in opened.values() for db in calls)
        with monkeypatch.context() as write:
            write.setattr(sqlite_pool, "open_budgeted_sqlite", connect)
            memory.remove(hits[0].entry_id)
        assert not memory.confirm_scoped_access(hits[:1], allowed)
        with barrier.snapshot() as seen:
            assert hits[0].entry_id in seen.blocked([(hits[0].entry_id, "")])
        step_looks.forget_all()
        with pytest.raises(sqlite3.ProgrammingError):
            opened[barrier.path][-1].execute("SELECT 1")
        with barrier.snapshot() as latest:
            assert latest.revision == seen.revision
        old = barrier.path.with_suffix(".old")
        barrier.path.rename(old)
        barrier.path.symlink_to(old)
        with pytest.raises((ValueError, OSError)):
            with barrier.snapshot():
                pytest.fail("不能沿链接复用删除账")
    for calls in opened.values():
        for db in calls:
            with pytest.raises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
