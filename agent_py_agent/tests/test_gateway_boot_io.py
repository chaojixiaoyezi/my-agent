"""启动读取只随待恢复数据和未合并的 WAL 增长。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from agent_py_agent.agent.gateway_parts.request_ready_index import select_ready_requests
from agent_py_agent.agent.user_space import gateway_db_rescue, kept_files


def _populate(db, n):
    db.execute("""WITH RECURSIVE t(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM t WHERE i<?)
        INSERT INTO kept_files(family,key,body,mtime_ns,revision,pending)
        SELECT 'gateway_request_done', printf('gwreq-%08d.json',i),
               CAST(printf('{"source":"%s","id":"gwreq-%08d"}',
               CASE WHEN i%2 THEN 'tui' ELSE 'feishu' END, i) AS BLOB),i,i,0 FROM t""", (n,))
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


def test_unclean_open_only_visits_bounded_pages(tmp_path, monkeypatch):
    connect = sqlite3.connect
    counts = []
    statements = []
    ticks = 0

    def tick():
        nonlocal ticks
        ticks += 1

    def instrument(path, *args, **kwargs):
        conn = connect(path, *args, **kwargs)
        opened.append(conn)
        conn.set_progress_handler(tick, 1000)
        conn.set_trace_callback(statements.append)
        return conn

    enable = kept_files.enable_gateway_on_startup

    def hand_over(root):
        probe = opened[0]
        enable(root)
        assert len(opened) >= 2 and not probe.in_transaction

    for n in (45_000, 450_000):
        root = tmp_path / str(n)
        root.mkdir()
        gateway_db_rescue.open_gateway_records(root)
        path = kept_files.db_path_for_root(root)
        kept_files.close_connections(root)
        with closing(connect(path)) as db:
            _populate(db, n)
            db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            db.execute("UPDATE kept_files SET revision=? WHERE rowid=1", (n,))
            db.commit()
        (root / "gateway_state.json").write_text('{"status":"running"}')
        with monkeypatch.context() as patch:
            opened = []
            patch.setattr(sqlite3, "connect", instrument)
            patch.setattr(kept_files, "enable_gateway_on_startup", hand_over)
            ticks = 0
            statements.clear()
            try:
                gateway_db_rescue.open_gateway_records(root)
                counts.append((ticks, len(statements)))
                with kept_files.read_connection(root) as db:
                    assert db.execute("SELECT revision FROM kept_files WHERE rowid=1").fetchone()[0] == n
            finally:
                kept_files.close_connections(root)
    print("每千条虚拟机指令计一次、SQL 条数", counts)
    assert counts[0] == counts[1]
    assert not any("quick_check" in sql or "integrity_check" in sql for sql in statements)


def test_unclean_open_recovers_the_dispatch_index_without_a_whole_database_scan(tmp_path, monkeypatch):
    root = tmp_path / "gateway"
    root.mkdir()
    pending = root / "requests/pending"
    gateway_db_rescue.open_gateway_records(root)
    path = kept_files.db_path_for_root(root)
    kept_files.close_connections(root)
    connect = sqlite3.connect
    with closing(connect(path)) as db:
        _populate(db, 45000)

    expected = {"gwreq-tui", "gwreq-feishu"}

    def selected():
        return {name.stem for name, _ in select_ready_requests(pending).candidates}

    try:
        gateway_db_rescue.open_gateway_records(root)
        for key in expected:
            payload = dict(id=key, status="pending", created_at=1., source=key.split("-")[1], prompt=key)
            kept_files.write(pending / f"{key}.json", json.dumps(payload).encode())
        assert selected() == expected
    finally:
        kept_files.close_connections(root)
    with closing(connect(path)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        page, = db.execute("SELECT rootpage FROM sqlite_master WHERE name='gateway_ready_queue_order'").fetchone()
        size, = db.execute("PRAGMA page_size").fetchone()
    with path.open("r+b") as stream:
        stream.seek((page - 1) * size)
        stream.write(b"\xff" * size)

    statements, results = [], []

    def trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", trace)
    for _ in range(2):
        (root / "gateway_state.json").write_text('{"status":"running","pid":777}')
        try:
            gateway_db_rescue.open_gateway_records(root)
            results.append(selected())
        except sqlite3.DatabaseError as error:
            results.append(error.sqlite_errorname)
        finally:
            kept_files.close_connections(root)
    assert results == [expected, expected]
    assert not any("quick_check" in sql for sql in statements)


def test_sqlite_can_release_shared_memory_during_rescue(tmp_path, monkeypatch):
    root = tmp_path / "gateway"
    root.mkdir()
    gateway_db_rescue.open_gateway_records(root)
    path = kept_files.db_path_for_root(root)
    kept_files.close_connections(root)
    pending = path.with_name(path.name + ".damaged-pending")
    rename = gateway_db_rescue.os.rename
    released = []

    with closing(sqlite3.connect(path)) as db:
        _populate(db, 45000)

        def move(part, target):
            if part.name == path.name + "-shm":
                # 前一个读者恰在探测和改名之间交还最后一个连接，SQLite 自行撤回了共享内存。
                db.close()
                released.append(not part.exists())
            rename(part, target)

        monkeypatch.setattr(gateway_db_rescue.os, "rename", move)
        gateway_db_rescue._set_aside(root, path, pending)
    assert released == [True]
    with closing(sqlite3.connect(pending)) as saved:
        assert saved.execute("SELECT count(*) FROM kept_files").fetchone()[0] == 45000
