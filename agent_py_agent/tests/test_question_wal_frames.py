"""长读期间反复借同一连接、换连接和原地回绕时，按本代已确认的提交计数。"""
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_question_wal_sync import _grow


@contextmanager
def _history(root, count, monkeypatch):
    path = kept_files.db_path_for_root(root, "gateway")
    wal = Path(f"{path}-wal")
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA page_size=4096")
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA synchronous=NORMAL")
        writer.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
        _grow(writer, count)
        with kept_files.transaction(root):
            pass
        kept_files.close_connections(root)
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        sql, probes, syncs, scheduled = [], [], [], []
        stat, sync = os.stat, os.fsync

        def observe_stat(p, *args, **kwargs):
            if p == wal or p == str(wal):
                probes.append(p)
            return stat(p, *args, **kwargs)

        def observe_sync(fd):
            info = os.fstat(fd)
            if os.path.samestat(info, stat(wal)):
                syncs.append((info.st_size - 32) // 4120)
            return sync(fd)

        def fill(n):
            writer.executemany("UPDATE history SET body=? WHERE id=1", (
                (bytes([1 + i % 2]) * (9000000 // count),) for i in range(n)
            ))

        def change(value, durable=False):
            with kept_files.transaction(root, durable=durable) as db:
                db.execute("UPDATE history SET body=? WHERE id=1", (bytes([value]) * (9000000 // count),))

        fill(999)
        assert wal.stat().st_size == 32 + 999 * 4120
        try:
            with kept_files._borrow_gateway_connection(path) as connection:
                connection.set_trace_callback(sql.append)
            monkeypatch.setattr(os, "stat", observe_stat)
            monkeypatch.setattr(os, "fsync", observe_sync)
            # 把后台提交停在入队处，使本轮所有事务看到同一物理文件。
            monkeypatch.setattr(sqlite_pool, "schedule_wal_checkpoint", lambda db, fn: scheduled.append(db))
            yield path, writer, change, fill, syncs, scheduled, sql, probes
            assert writer.execute("SELECT count(*) FROM history").fetchone() == (count,)
        finally:
            kept_files.close_connections(root)


@pytest.mark.parametrize("count", (4500, 45000))
def test_reads_and_zero_row_changes_skip_log_work(tmp_path, count, monkeypatch):
    with _history(tmp_path, count, monkeypatch) as (_, writer, change, _, syncs, scheduled, sql, probes):
        change(3)
        assert syncs == [1000]
        writer.execute("BEGIN")
        assert writer.execute("SELECT count(*) FROM history").fetchone() == (count,)
        sql.clear()
        probes.clear()
        for durable in (False, True, False):
            with kept_files.transaction(tmp_path, durable=durable) as db:
                assert db.execute("SELECT id FROM history WHERE id=1").fetchone() == (1,)
                db.execute("UPDATE history SET body=x'' WHERE id<0")
                with kept_files.transaction(tmp_path):
                    db.execute("INSERT OR IGNORE INTO history VALUES(1,x'')")
        writer.execute("ROLLBACK")
        counts = (sql.count("PRAGMA page_size"), len(probes), len(syncs) - 1, len(scheduled) - 1)
        assert counts == (0, 0, 0, 0)
        assert not any("wal_checkpoint" in command.lower() for command in sql)


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("use_noop", (True, False))
def test_sync_follows_confirmed_frames_across_connections_and_rewind(tmp_path, count, use_noop, monkeypatch):
    if not use_noop:
        monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 50, 4))
    with _history(tmp_path, count, monkeypatch) as (path, writer, change, fill, syncs, scheduled, sql, _):
        writer.execute("BEGIN")
        assert writer.execute("SELECT count(*) FROM history").fetchone() == (count,)
        change(3)
        change(4)
        with kept_files._borrow_gateway_connection(path):
            change(5)
        writer.execute("COMMIT")
        fill(996)
        change(6)
        change(7)
        assert (sql.count("PRAGMA page_size"), syncs, len(scheduled)) == (1, [1000, 2000], 2)
        assert writer.execute("PRAGMA wal_checkpoint(RESTART)").fetchone() == (0, 2000, 2000)
        # 文件仍有两千帧那么长，但新一代只有 999 帧。
        fill(998)
        change(8)
        assert syncs == [1000, 2000]
        change(9)
        assert syncs == [1000, 2000, 2000]
        assert sql.count("PRAGMA page_size") == 1


@pytest.mark.parametrize("count", (4500, 45000))
def test_full_and_failed_sync_set_different_boundaries(tmp_path, count, monkeypatch):
    with _history(tmp_path, count, monkeypatch) as (path, writer, change, fill, syncs, scheduled, _, _):
        change(3, durable=True)
        change(4)
        assert not syncs
        fill(998)
        real = os.fsync

        def fail(fd):
            if os.path.samestat(os.fstat(fd), Path(f"{path}-wal").stat()):
                raise OSError("模拟没有得到同步确认")
            return real(fd)

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail)
            change(5)
        assert len(scheduled) == 1 and not syncs
        change(6)
        change(7)
        assert syncs == [2001] and scheduled == [path, path]
        assert writer.execute("SELECT substr(body,1,1) FROM history WHERE id=1").fetchone() == (b"\x07",)


@pytest.mark.parametrize("count", (4500, 45000))
def test_failed_commit_retires_connection_and_skips_callbacks(tmp_path, count, monkeypatch):
    with _history(tmp_path, count, monkeypatch) as (_, writer, _, _, syncs, scheduled, _, _):
        writer.execute("CREATE TABLE children(parent INTEGER REFERENCES history(id) DEFERRABLE INITIALLY DEFERRED)")
        callbacks = []
        with pytest.raises(sqlite3.IntegrityError):
            with kept_files.transaction(tmp_path, durable=False) as failed:
                failed.execute("INSERT INTO children VALUES(-1)")
                kept_files.after_commit(tmp_path, lambda: callbacks.append(1))
        with pytest.raises(sqlite3.ProgrammingError):
            failed.execute("SELECT 1")
        assert not callbacks and not syncs and not scheduled
        with kept_files.transaction(tmp_path, durable=False) as fresh:
            fresh.execute("INSERT INTO children VALUES(?)", (count,))
            kept_files.after_commit(tmp_path, lambda: callbacks.append(2))
        assert writer.execute("SELECT parent FROM children").fetchall() == [(count,)]
        assert callbacks == [2] and len(syncs) == 1 and len(scheduled) == 1


@pytest.mark.parametrize("count", (4500, 45000))
def test_unchanged_full_update_cannot_acknowledge_another_writers_frames(tmp_path, count, monkeypatch):
    with _history(tmp_path, count, monkeypatch) as (_, writer, change, _, syncs, _, _, _):
        with kept_files.transaction(tmp_path) as db:
            db.execute("UPDATE history SET body=body WHERE id=1")
        change(8)
        assert Path(f"{kept_files.db_path_for_root(tmp_path)}-wal").stat().st_size == 32 + 1000 * 4120
        assert syncs == [1000]


@pytest.mark.parametrize("count", (4500, 45000))
def test_earlier_sync_returning_last_cannot_rewind_confirmed_frames(tmp_path, count, monkeypatch):
    with _history(tmp_path, count, monkeypatch) as (_, _, change, fill, syncs, _, _, _):
        entered, release = threading.Event(), threading.Event()
        original = os.fsync

        def held(fd):
            original(fd)
            if threading.current_thread() is first:
                entered.set()
                assert release.wait(10)

        monkeypatch.setattr(os, "fsync", held)
        first = threading.Thread(target=change, args=(3,))
        first.start()
        try:
            assert entered.wait(5)
            fill(999)
            change(4)
            assert syncs == [1000, 2000]
        finally:
            release.set()
            first.join(10)
        assert not first.is_alive()
        change(5)
        assert syncs == [1000, 2000]


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 53, 1), reason="旧 SQLite 说不出已提交到哪一帧，撤销以后每笔都多等一次磁盘")
@pytest.mark.parametrize("count", (4500, 45000))
def test_rolled_back_spill_does_not_move_the_confirmed_end(tmp_path, count, monkeypatch):
    with _history(tmp_path, count, monkeypatch) as (path, writer, change, fill, syncs, _, _, _):
        writer.execute("PRAGMA cache_size=16")
        writer.execute("BEGIN")
        writer.execute("UPDATE history SET body=randomblob(length(body))")
        writer.execute("ROLLBACK")
        assert Path(f"{path}-wal").stat().st_size > 32 + 2000 * 4120
        change(3)
        change(4)
        assert len(syncs) == 1
        fill(998)
        change(5)
        assert len(syncs) == 2
