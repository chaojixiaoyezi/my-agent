"""S3-8a：只读投影的提交一致性交给 SQLite 原生读事务，换库只认身份。

锁定（N7）：
- 回滚日志库上，读期间的普通提交（size/mtime/ctime 变化）不再判为代次变化，读到的是已提交的新值。
- 写者持 RESERVED、存在 -journal 时，读者照常读到上一次提交的数据，不再报 EAGAIN。
- WAL 侧车的正常生命周期（WAL 已删、SHM 尚在）不再判为代次变化。
- 没有任何侧车时用 immutable 读冷 WAL：读期间别人的提交只进 WAL、主库文件没动，仍算数。
- 仍然失效的情形：主库被换（inode 变化）；读冷 WAL 期间主库文件变化。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)


def _prepare(path, journal="delete"):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(f"PRAGMA journal_mode={journal}").fetchone()[0] == journal
        db.execute("CREATE TABLE proof(value INTEGER)")
        db.execute("INSERT INTO proof VALUES (17)")
        db.commit()


def _write(path, value):
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("UPDATE proof SET value=?", (value,))
        writer.commit()


def _sidecars(path):
    return {suffix for suffix in ("-journal", "-wal", "-shm") if os.path.exists(f"{path}{suffix}")}


def test_ordinary_commit_on_a_rollback_journal_projection_is_not_a_generation_change(tmp_path):
    path = tmp_path / "private" / "projection.db"
    _prepare(path)
    with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
        before = os.stat(path)
        _write(path, 18)  # 打开之后、首读之前的普通提交
        assert (os.stat(path).st_mtime_ns, os.stat(path).st_ctime_ns) != (before.st_mtime_ns, before.st_ctime_ns)
        reader.execute("BEGIN")
        assert reader.execute("SELECT value FROM proof").fetchone() == (18,)
        reader.rollback()


def test_writer_holding_reserved_with_a_journal_does_not_fail_the_read(tmp_path):
    path = tmp_path / "private" / "projection.db"
    _prepare(path)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE proof SET value=99")
        assert "-journal" in _sidecars(path)
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
            reader.execute("BEGIN")
            assert reader.execute("SELECT value FROM proof").fetchone() == (17,)  # 上一次提交
            reader.rollback()
        writer.rollback()


def test_wal_removed_before_shm_is_not_a_generation_change(tmp_path):
    path = tmp_path / "private" / "projection.db"
    _prepare(path, journal="wal")
    with closing(sqlite3.connect(path)) as holder:
        holder.execute("SELECT 1").fetchone()
        _write(path, 18)
        holder.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        os.unlink(f"{path}-wal")  # 最后一个连接关闭时先删 WAL、后删 SHM：中间态
        assert _sidecars(path) == {"-shm"}
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
            reader.execute("BEGIN")
            assert reader.execute("SELECT value FROM proof").fetchone() == (18,)
            reader.rollback()


def test_replaced_database_still_invalidates_the_read(tmp_path):
    path = tmp_path / "private" / "projection.db"
    _prepare(path)
    replacement = tmp_path / "private" / "replacement.db"
    _prepare(replacement)
    with pytest.raises(ProjectionReadUnavailableError) as failed:
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
            reader.execute("SELECT value FROM proof").fetchone()
            os.replace(replacement, path)
    assert failed.value.reason == "projection_generation_changed"


def test_cold_wal_read_still_requires_an_unchanged_file(tmp_path):
    path = tmp_path / "private" / "projection.db"
    _prepare(path, journal="wal")
    assert _sidecars(path) == set()  # 所有连接已关，侧车已删：冷 WAL
    with pytest.raises(ProjectionReadUnavailableError) as failed:
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
            assert reader.execute("SELECT value FROM proof").fetchone() == (17,)
            _write(path, 18)  # 写者关闭时把 WAL 检查点回主库，immutable 读者看不到锁
    assert failed.value.reason == "projection_generation_changed"


def test_cold_wal_read_survives_a_commit_that_stays_in_the_wal(tmp_path):
    """看的中途有人打开库、把提交写进 WAL：主库文件没动，这一眼仍是打开那一刻的完整内容，下一眼看到新提交。"""
    path = tmp_path / "private" / "projection.db"
    _prepare(path, journal="wal")
    assert _sidecars(path) == set()
    with closing(sqlite3.connect(path)) as writer:
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
            assert reader.execute("SELECT value FROM proof").fetchone() == (17,)
            writer.execute("UPDATE proof SET value=18")
            writer.commit()
            assert "-wal" in _sidecars(path)
            assert reader.execute("SELECT value FROM proof").fetchone() == (17,)
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
            assert reader.execute("SELECT value FROM proof").fetchone() == (18,)
