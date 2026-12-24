"""T8-01：停放借出前再核库头；库已判损坏时关闭连接不做 checkpoint；主文件坏而 WAL 完整的投影按损坏重建；新线程凭同目录原账重建属主用量库。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import usage_index as usage_index_module
from agent_py_agent.agent.io import sqlite_recovery
from agent_py_agent.agent.io.sqlite_scope import connect_projection_sqlite, scoped_connection
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    close_runtime_connection,
    guarded_runtime_connect,
    request_runtime_db_recovery,
    retire_idle_runtime_connections,
)

_PROOF = {"canonical_rows": 1}
_DAMAGE = b"not a sqlite database, kept as evidence"
# 关闭时不做 checkpoint 要靠 Python 3.12 起的 Connection.setconfig；3.11 上生产代码照旧关闭，这些用例跳过。
needs_setconfig = pytest.mark.skipif(not hasattr(sqlite3.Connection, "setconfig"),
                                     reason="sqlite3 Connection.setconfig needs Python 3.12+")


# 函数用途: 数一个库在跨线程停放栈里的连接条数。
def _parked_count(db: Path) -> int:
    path = Path(os.path.abspath(db))
    with recovery_guard._PARKED_LOCK:
        return sum(len(stack) for key, stack in recovery_guard._PARKED.items() if key[0] == path)


# 函数用途: 读出投影恢复写下的结果回执。
def _result(db: Path) -> dict:
    return json.loads(Path(str(db) + ".recovery-result.json").read_text())


# 函数用途: 建一个 WAL 模式、表与页 1 都只在 WAL 里的投影库（建库连接关闭时不 checkpoint）。
def _wal_projection(tmp_path: Path) -> Path:
    db = tmp_path / "projection.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE rows(id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO rows VALUES ('known')")
    conn.commit()
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    conn.close()
    assert Path(f"{db}-wal").stat().st_size
    return db


# 函数用途: 原位覆写主文件开头（不换 inode），返回覆写后的主文件字节。
def _overwrite_header(db: Path) -> bytes:
    with db.open("r+b") as handle:
        handle.write(_DAMAGE)
    return db.read_bytes()


# 函数用途: 建一个带原账证明检查的停放投影库，验证停放借出前的库头复核与重建门禁。
def _parked_projection(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "thread-a.jsonl"
    source.touch()
    db = tmp_path / "shared-projection.sqlite3"
    with closing(sqlite3.connect(db)) as init_conn:
        init_conn.execute("PRAGMA journal_mode=WAL")
        init_conn.execute("CREATE TABLE IF NOT EXISTS rows(id TEXT PRIMARY KEY)")
        init_conn.commit()
    with scoped_connection(db, False, lambda: connect_projection_sqlite(db, reusable=True), shared=("t8-01", "usage")) as conn:
        conn.execute("SELECT id FROM rows").fetchall()
    assert _parked_count(db) == 1
    return db, source


def _sibling_proof(directory: Path) -> dict | None:
    for stem, regular in usage_index_module._legacy_source_names(directory):
        if regular:
            archive_dir = directory / "archive" / stem
            if (directory / f"{stem}.jsonl").is_file() or (archive_dir / "manifest.json").is_file():
                return {"siblings": True}
    return None


# 函数用途: 停放的写连接在库被原位覆写后借出：yield 之前发现坏库头并重建；关闭它不 checkpoint，损坏字节原样进备份。
@needs_setconfig
def test_parked_usage_borrow_rebuilds_overwritten_projection(tmp_path, monkeypatch):
    db, _source = _parked_projection(tmp_path)
    db.write_bytes(_DAMAGE)
    with scoped_connection(
        db, False, lambda: connect_projection_sqlite(db, reusable=True),
        rebuild_projection=lambda: _sibling_proof(tmp_path), shared=("t8-01", "usage"),
    ) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    result = _result(db)
    assert result["receipt"] == {"projection_rebuild": True, "canonical_replay_required": True}
    assert (db.parent / result["backup"]).read_bytes() == _DAMAGE


# 函数用途: 停放借出发现坏库头、本线程与同目录都没有原账时照旧拒绝重建，坏字节留在原处。
@needs_setconfig
def test_parked_usage_borrow_without_canonical_ledgers_defers(tmp_path, monkeypatch):
    db, source = _parked_projection(tmp_path)
    source.unlink()
    db.write_bytes(_DAMAGE)
    with pytest.raises(RuntimeDatabaseDeferred) as caught:
        with scoped_connection(
            db, False, lambda: connect_projection_sqlite(db, reusable=True),
            rebuild_projection=lambda: _sibling_proof(tmp_path), shared=("t8-01", "usage"),
        ):
            pytest.fail("missing canonical ledgers cannot prove an empty rebuild")
    assert "canonical_sources_unverified" in str(caught.value)
    assert db.read_bytes() == _DAMAGE


# 函数用途: 借出方发现坏库头后关掉自己借出的停放连接、退役同库其它停放连接；无论哪条是该库最后一条连接，关闭都不
#   checkpoint（WAL 里有页 1，checkpoint 会改好库头、骗过新开探针），恢复拿到原样损坏字节。
@needs_setconfig
@pytest.mark.parametrize("tags", [("a",), ("a", "b")], ids=["borrowed-is-last", "sibling-is-last"])
def test_parked_damage_closes_connections_without_checkpoint(tmp_path, tags):
    db = _wal_projection(tmp_path)

    # 函数用途: 以可停放方式打开投影库。
    def connect():
        return connect_projection_sqlite(db, reusable=True)

    for tag in tags:
        with scoped_connection(db, False, connect, shared=("t8-01", tag)) as conn:
            assert conn.execute("SELECT id FROM rows").fetchall() == [("known",)]
    assert _parked_count(db) == len(tags)
    damaged = _overwrite_header(db)
    with scoped_connection(db, False, connect, rebuild_projection=lambda: _PROOF, shared=("t8-01", "a")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    result = _result(db)
    assert result["receipt"] == {"projection_rebuild": True, "canonical_replay_required": True}
    assert (tmp_path / result["backup"]).read_bytes() == damaged


# 函数用途: 主文件头被覆写、WAL 仍含全部页时 SQLite 视图完好，但投影打开方按库头拒绝；恢复按损坏重建，不判健康。
@needs_setconfig
def test_projection_with_complete_wal_but_overwritten_header_is_rebuilt(tmp_path):
    db = _wal_projection(tmp_path)
    damaged = _overwrite_header(db)
    request_runtime_db_recovery(db, reason="sqlite_structural_error")
    report = sqlite_recovery.recover_sqlite_database(db, automatic=True, rebuild_projection=lambda: _PROOF)
    assert report["status"] == "recovered", report
    assert (tmp_path / report["backup"]).read_bytes() == damaged
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


# 函数用途: 库有待处理的结构损坏意图时，最后一条连接关闭（直接关闭或从停放栈退役）不 checkpoint，WAL 与主文件原样留给恢复。
@needs_setconfig
@pytest.mark.parametrize("route", ["close", "parked"])
def test_corruption_intent_suppresses_close_checkpoint(tmp_path, route):
    db = _wal_projection(tmp_path)
    if route == "close":
        conn = guarded_runtime_connect(db, lambda: sqlite3.connect(db))
        assert conn.execute("SELECT id FROM rows").fetchall() == [("known",)]
    else:
        with scoped_connection(db, False, lambda: connect_projection_sqlite(db, reusable=True),
                               shared=("t8-01", "intent")) as conn:
            assert conn.execute("SELECT id FROM rows").fetchall() == [("known",)]
        assert _parked_count(db) == 1
    before, wal = db.read_bytes(), Path(f"{db}-wal").read_bytes()
    request_runtime_db_recovery(db, reason="sqlite_structural_error")
    if route == "close":
        close_runtime_connection(conn)
    else:
        retire_idle_runtime_connections(db)
        assert _parked_count(db) == 0
    assert db.read_bytes() == before
    assert Path(f"{db}-wal").read_bytes() == wal


# 函数用途: 属主共用投影库在旧线程有原账、新线程尚无原账时，新线程撞上坏库可凭同目录其它线程原账重建。
def test_new_thread_rebuilds_shared_usage_projection_from_sibling_ledgers(tmp_path):
    db, _old_source = _parked_projection(tmp_path)
    retire_idle_runtime_connections(db)
    db.write_bytes(_DAMAGE)
    with scoped_connection(
        db, False, lambda: connect_projection_sqlite(db, reusable=True),
        rebuild_projection=lambda: _sibling_proof(tmp_path), shared=("t8-01", "new"),
    ) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert _result(db)["receipt"]["projection_rebuild"] is True
    with scoped_connection(
        db, False, lambda: connect_projection_sqlite(db, reusable=True),
        rebuild_projection=lambda: _sibling_proof(tmp_path), shared=("t8-01", "old"),
    ) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


# 函数用途: 同目录只有非原账（别的后缀、指向外部的 *.jsonl 链接、没有清单的封存目录）时不算重建证明；封存清单算。
def test_only_plain_sibling_ledgers_prove_shared_usage_rebuild(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "real.jsonl").touch()
    root = tmp_path / "usage"
    (root / "archive" / "thread-gone").mkdir(parents=True)
    (root / "notes.txt").touch()
    (root / "linked.jsonl").symlink_to(outside / "real.jsonl")
    assert _sibling_proof(root) is None
    (root / "archive" / "thread-gone" / "manifest.json").write_text("{}")
    assert _sibling_proof(root) == {"siblings": True}
