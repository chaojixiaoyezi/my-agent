"""比较相同操作在十倍已结历史下的工作量。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

from agent_py_agent.agent.agent_core.model import llm_metrics
from agent_py_agent.agent.contracts.model_call_ledger import ModelCallRecord


# 函数用途: 用 SQLite 虚拟机指令数衡量扫描工作，避开系统页缓存和机器负载。
@contextmanager
def _sql_work(conn: sqlite3.Connection):
    work = [0]
    statements = []

    # 函数用途: 只计数，不打断被测操作。
    def tick():
        work[0] += 1
        return 0

    conn.set_trace_callback(statements.append)
    conn.set_progress_handler(tick, 1)
    try:
        yield work
    finally:
        conn.set_progress_handler(None, 0)
        conn.set_trace_callback(None)
        for sql in statements:
            if sql.lstrip().upper().startswith(("SELECT", "WITH", "DELETE", "INSERT")):
                print("PLAN", [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)])


# 函数用途: 对照两次相同操作的工作量，并保留报告所需的原始数字。
def _bounded(place, counts, slack=0):
    print(place, counts)
    assert counts[1] <= counts[0] + slack


# 函数用途: 通过真实写入口核对普通新增、重复回执、整批清理与小限额。
def test_model_record_boundary(tmp_path, monkeypatch):
    database = llm_metrics._record_database
    counts = []
    duplicate = []

    # 函数用途: 只统计写入交易，排除建表和造数。
    @contextmanager
    def measured(home):
        with database(home) as conn, _sql_work(conn) as work:
            yield conn
            measured.steps = work[0]

    monkeypatch.setattr(llm_metrics, "_record_database", measured)
    record = ModelCallRecord(call_id="new", backend="echo", model="m", input_tokens=2,
                             status="finished", started_at=100., finished_at=102.)
    for n in (5_000, 50_000):
        root = tmp_path / str(n)
        config = SimpleNamespace(llm_call_records_enabled=True, llm_call_records_max_rows=n)
        agent = SimpleNamespace(config=config, home_paths=SimpleNamespace(owner_id="local/main", owner_home_dir=root))
        with database(root) as conn:
            conn.executemany(
                "INSERT INTO llm_call_records(record_id,call_id,owner_id,status,started_at,created_at) "
                "VALUES(?,?,'local/main','completed',0,?)", ((str(i), str(i), i) for i in range(n)),
            )
        llm_metrics.make_record_sink(agent)(record)
        counts.append(measured.steps)
        llm_metrics.make_record_sink(agent)(record)
        duplicate.append(measured.steps)
    print("model insert", counts, "duplicate", duplicate)
    assert counts[1] <= counts[0] + 30 and duplicate[1] <= duplicate[0] + 30
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == n + 1
        stride = n // 100 + 1
        conn.execute("UPDATE llm_call_records SET rowid=? WHERE call_id='new'", ((n // stride + 1) * stride - 1,))
    from dataclasses import replace

    llm_metrics.make_record_sink(agent)(replace(record, call_id="boundary"))
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == n
        conn.execute("DELETE FROM llm_call_records WHERE rowid < ?", (n - 10,))
    config.llm_call_records_max_rows = 3
    llm_metrics.make_record_sink(agent)(replace(record, call_id="boundary"))
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] > 3
    llm_metrics.make_record_sink(agent)(replace(record, call_id="small"))
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == 3
    config.llm_call_records_max_rows = 0
    llm_metrics.make_record_sink(agent)(replace(record, call_id="unlimited"))
    with database(root) as conn:
        assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == 4
