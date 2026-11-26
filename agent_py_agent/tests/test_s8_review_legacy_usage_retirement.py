"""T8-14：旧用量库只读核对期间新出现的侧车（并发旧连接写进 -wal 的未核数据）判为来源变化，不随主库一起删掉。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import owner_usage_index
from agent_py_agent.tests.test_s8_4_owner_usage_index_merge import _make_legacy, _retire, _store

# 并发写者关闭时不 checkpoint 要靠 Python 3.12 起的 Connection.setconfig；3.11 上跳过。
needs_setconfig = pytest.mark.skipif(not hasattr(sqlite3.Connection, "setconfig"),
                                     reason="sqlite3 Connection.setconfig needs Python 3.12+")


# 函数用途: 以不 checkpoint 的方式提交一条语句后关闭，提交的数据只留在 -wal 里。
def _commit_into_wal(legacy, statement):
    writer = sqlite3.connect(legacy)
    writer.execute(statement)
    writer.commit()
    writer.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    writer.close()


# 函数用途: WAL 模式的旧库：核对之后若有并发旧连接提交一行并不 checkpoint 地关闭，-wal 里的未核数据不能被当成已证明数据删除
#   （-wal 是核对期间新出现的，或核对前已有、期间被追加的都一样）；安静时照常退役。
@needs_setconfig
@pytest.mark.parametrize("scenario", ["quiet", "new-wal", "existing-wal"])
def test_legacy_wal_written_during_verification_blocks_retirement(tmp_path, monkeypatch, scenario):
    usage, [thread_id] = _store(tmp_path / "owner", 1)
    try:
        index = _make_legacy(usage, thread_id)
        legacy = index.legacy_path
        with closing(sqlite3.connect(legacy)) as conn:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        if scenario == "existing-wal":
            _commit_into_wal(legacy, "CREATE TABLE unrelated(a)")
        assert Path(f"{legacy}-wal").exists() is (scenario == "existing-wal")
        real = owner_usage_index._legacy_covers

        # 函数用途: 照常核对后，模拟一个不经代次门的旧连接提交一行、关闭时不 checkpoint（数据只在新 -wal 里）。
        def covers_then_late_commit(conn, old, owner, count):
            matched = real(conn, old, owner, count)
            if scenario != "quiet":
                _commit_into_wal(legacy, "INSERT INTO events VALUES ('late', 'unverified')")
            return matched

        monkeypatch.setattr(owner_usage_index, "_legacy_covers", covers_then_late_commit)
        result = _retire(index)
        if scenario == "quiet":
            assert result["status"] == "retired", result
            assert not legacy.exists()
            return
        assert result == {"status": "disputed", "reason": "coverage_mismatch_or_source_changed"}
        with closing(sqlite3.connect(legacy)) as conn:
            assert conn.execute("SELECT digest FROM events WHERE id='late'").fetchone() == ("unverified",)
    finally:
        assert usage.wait_window_sources(10)
