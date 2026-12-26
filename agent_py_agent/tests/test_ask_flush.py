"""一次真实网关问答中，只有对外承诺和不可重做的动作需要等磁盘。"""
from __future__ import annotations

import os
import sqlite3

from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger


# 函数用途: 模拟断电只留下最后一次同步时的 WAL 前缀。调用前所有连接均已关闭。
def _cut_wal(path, length):
    os.truncate(path.with_name(path.name + "-wal"), length)
    path.with_name(path.name + "-shm").unlink(missing_ok=True)


# 函数用途: 上一批日账、租户账和总数一同保留，断电最多丢尾批，不会因为关短连接每次都写回主库。
def test_cost_wal_survives_reopen_and_losing_its_tail(tmp_path):
    path = tmp_path / "metrics" / "cost.sqlite3"
    ledger = CostLedger(database=path)
    with ledger._connect() as db:
        assert db.execute("PRAGMA synchronous").fetchone() == (1,)
        assert db.getconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE)
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("INSERT INTO cost_totals VALUES ('', '', 12)")
    wal = path.with_name(path.name + "-wal")
    length = wal.stat().st_size
    ledger._persist({("one", "2026-12-26"): 5.5})
    assert wal.stat().st_size > length
    _cut_wal(path, length)
    later = CostLedger(database=path)
    later._persist({("two", "2026-12-26"): 3.0})
    assert later.tenant_cost("one") == 0
    assert later.tenant_cost("two") == 3
    assert later.total_cost() == 15
