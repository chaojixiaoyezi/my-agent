"""一次真实网关问答中，只有对外承诺和不可重做的动作需要等磁盘。"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.agent_core.orchestration.pending_inbox import _child_ids
from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger
from agent_py_agent.agent.subagents.services.persistence import owner_capacity, run_index
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent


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


@pytest.mark.parametrize("index", [run_index.SubagentRunIndex, owner_capacity._CapacityIndex])
# 函数用途: 表和代次刚建完但还没通过池的校验时退出，不能留下已单独提交的半套表。
def test_birth_is_one_transaction(tmp_path, monkeypatch, index):
    folder = tmp_path / "store"
    initialize = run_index._RunIndexPool._initialize
    commits = []

    # 函数用途: 在最后一次身份复核之前让建库失败。
    def interrupted(pool, db):
        db.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
        assert initialize(pool, db)
        raise InterruptedError("模拟初始化中止")

    with monkeypatch.context() as patch:
        patch.setattr(run_index._RunIndexPool, "_initialize", interrupted)
        with pytest.raises(InterruptedError):
            index(folder)
    with closing(sqlite3.connect(folder / index.filename)) as db:
        assert db.execute("SELECT count(*) FROM sqlite_master").fetchone() == (0,)
    assert commits == []
    with index(folder).committed() as db:
        assert index.schema_current(db)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


# 函数用途: 父任务查看子项不能创建两套库，真正首写的待办在下一次打开后仍可见。
def test_child_read_does_not_install_stores(tmp_path):
    agent = _owner_agent(tmp_path, "tui")
    index = agent.subagents.persistence.run_index
    assert _child_ids(agent, "parent", "", False, 10) == []
    assert not index.path.exists()
    assert not (index.capacity_directory / owner_capacity._CapacityIndex.filename).exists()
    index.mark_pending("child")
    assert run_index.SubagentRunIndex(index.workspace, read_only=True).pending_record("child")
