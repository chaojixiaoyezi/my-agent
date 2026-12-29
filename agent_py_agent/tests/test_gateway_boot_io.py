"""启动读取只随待恢复数据和未合并的 WAL 增长。"""
from __future__ import annotations

import sqlite3
from contextlib import closing

from agent_py_agent.agent.user_space import gateway_db_rescue, kept_files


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
        conn.set_progress_handler(tick, 1000)
        conn.set_trace_callback(statements.append)
        return conn

    for n in (45_000, 450_000):
        root = tmp_path / str(n)
        root.mkdir()
        gateway_db_rescue.open_gateway_records(root)
        path = kept_files.db_path_for_root(root)
        kept_files.close_connections(root)
        with closing(connect(path)) as db:
            db.execute("""WITH RECURSIVE t(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM t WHERE i<?)
                INSERT INTO kept_files(family,key,body,mtime_ns,revision,pending)
                SELECT 'gateway_request_done', printf('gwreq-%08d.json',i),
                       CAST(printf('{"source":"%s","id":"gwreq-%08d"}',
                       CASE WHEN i%2 THEN 'tui' ELSE 'feishu' END, i) AS BLOB),i,i,0 FROM t""", (n,))
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            db.execute("UPDATE kept_files SET revision=? WHERE rowid=1", (n,))
            db.commit()
        (root / "gateway_state.json").write_text('{"status":"running"}')
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", instrument)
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
