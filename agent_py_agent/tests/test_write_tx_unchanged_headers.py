"""两个现有索引再开时不重写当前的 SQLite 文件头；初始化和恢复仍由原索引负责。"""
from __future__ import annotations

import sqlite3

import pytest

from agent_py_agent.agent.artifacts import registry_locator
from agent_py_agent.agent.conversation.message_scan import _hot_dedupe_db


@pytest.mark.parametrize("index", ["artifact", "message"])
def test_reopen_incremental_index_does_not_rewrite_existing_header(tmp_path, monkeypatch, index):
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    (owner / "data").mkdir(mode=0o700)
    (owner / "data" / "artifacts").mkdir(mode=0o700)
    hot = owner / "history.jsonl"
    hot.write_text('{"text":"巡检"}\n', encoding="utf-8")
    hot.chmod(0o600)

    def opening():
        return registry_locator.connection(owner) if index == "artifact" else _hot_dedupe_db(hot, create=True)

    with opening() as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    writes = []
    original = sqlite3.connect

    def observe(*args, **kwargs):
        connection = original(*args, **kwargs)
        connection.set_trace_callback(
            lambda sql: writes.append(sql) if sql.replace(" ", "").upper() == "PRAGMAAUTO_VACUUM=INCREMENTAL" else None
        )
        return connection

    monkeypatch.setattr(sqlite3, "connect", observe)
    with opening() as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    assert len(writes) == 0

    with pytest.raises(InterruptedError, match="synthetic reopen interrupted"):
        with opening() as db:
            assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
            raise InterruptedError("synthetic reopen interrupted")
    with opening() as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    assert len(writes) == 0
