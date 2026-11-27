"""S2-8：WAL 治理。

锁定：
- runtime.db 与 local.db 的写连接设置 journal_size_limit（WAL 回绕时截到上限）。
- 作用域缓存的连接借出期间计入健康快照的最老借出时长；归还后不再计入。
- 健康快照对超过回绕截断上限的 WAL 告警。
- runtime_history 维护片的 TRUNCATE 不等读者：读者停在最新帧时立即放弃，不按业务 30 秒忙等
  （等待中的 TRUNCATE 会挡住同库所有写者）。
"""
from __future__ import annotations

import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import status_health
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.runtime_db import history_retention
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget


# LLM: Q-26：进程级 SQLite 缓存额度与跨线程停放栈在同一进程的测试之间共用；先跑的测试留下的闲置连接会占满缓存名额
#   （本文件的连接归还时就不再缓存），也会混进退役计数。每个用例开始前按闲置期限到期回收一遍。
# 函数用途: 用例开始前回收同进程别的测试留下的闲置与停放连接。
@pytest.fixture(autouse=True)
def _retire_leftover_idle_connections():
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)


def test_runtime_and_local_write_connections_set_the_journal_size_limit(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    with repo._runtime_connection() as conn:
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == SQLITE_JOURNAL_SIZE_LIMIT_BYTES
    store = LocalStore(tmp_path / "local" / "local.db")
    with store._connection() as conn:
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == SQLITE_JOURNAL_SIZE_LIMIT_BYTES


# 双轨审查 D-P1-8：runtime_history 维护通道用 existing_only 连接做批量删除与检查点；上限是连接级设置，这条连接也要有。
def test_existing_only_maintenance_connection_sets_the_journal_size_limit(tmp_path):
    with RuntimeRepository(tmp_path / "runtime.db")._runtime_connection():
        pass
    with RuntimeRepository(tmp_path / "runtime.db", existing_only=True)._runtime_connection() as conn:
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == SQLITE_JOURNAL_SIZE_LIMIT_BYTES


def test_health_snapshot_reports_the_oldest_scope_lease(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(health_metrics, "monotonic", lambda: clock[0])
    repo = RuntimeRepository(tmp_path / "runtime.db")
    key = str(repo.db_path)
    with sqlite_connection_scope(True):
        with repo._runtime_connection():
            clock[0] = 107.5
            row = sqlite_pool.sqlite_health_snapshot()["by_db"][key]
            assert row["in_use"] == 1 and row["oldest_lease_seconds"] == 7.5
        row = sqlite_pool.sqlite_health_snapshot()["by_db"][key]
        assert row["in_use"] == 0 and row["idle"] == 1 and row["oldest_lease_seconds"] == 0.0
        # 再次借出从新的起点计时。
        with repo._runtime_connection():
            clock[0] = 109.0
            assert sqlite_pool.sqlite_health_snapshot()["by_db"][key]["oldest_lease_seconds"] == 1.5


def test_health_sample_alarms_on_wal_over_the_reset_limit(tmp_path, monkeypatch):
    large, small = tmp_path / "large.db", tmp_path / "small.db"
    for path, size in ((large, SQLITE_JOURNAL_SIZE_LIMIT_BYTES + 1), (small, 4096)):
        with open(f"{path}-wal", "wb") as handle:
            handle.truncate(size)
    snapshot = {"fds": {"total": 10, "soft_limit": 1000},
                "sqlite": {"total": {}, "by_db": {str(large): {"in_use": 1, "idle": 0},
                                                  str(small): {"in_use": 0, "idle": 1}}}}
    monkeypatch.setattr(sqlite_pool, "connection_budget_snapshot", lambda: snapshot)
    sample, _state = status_health._sample()
    alarms = {row["bytes"]: row["alarm"] for row in sample["wal_bytes_top"]}
    assert alarms == {SQLITE_JOURNAL_SIZE_LIMIT_BYTES + 1: True, 4096: False}


def test_history_vacuum_truncate_does_not_wait_for_a_reader(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    path = repo.db_path
    # 读者连接先打开，写者关闭时就不是最后一个连接，WAL 留着待回填。
    reader = sqlite3.connect(path, isolation_level=None)
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        # 读一次才挂上 WAL 共享内存；否则写者关闭时会以为自己是最后一个连接，回填并删掉 WAL。
        reader.execute("SELECT count(*) FROM sqlite_master").fetchone()
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE filler(x)")
        writer.execute("BEGIN")
        writer.executemany("INSERT INTO filler VALUES(?)", [("x" * 3000,) for _ in range(400)])
        writer.execute("COMMIT")
        # 先把数据回填进主库，随后的删除与页回收只在 WAL 里，主库仍按旧大小留着。
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        writer.execute("DELETE FROM filler")
        writer.execute("PRAGMA incremental_vacuum").fetchall()
        writer.close()
        page_size = reader.execute("PRAGMA page_size").fetchone()[0]
        assert os.stat(path).st_size > reader.execute("PRAGMA page_count").fetchone()[0] * page_size
        # 读者停在最新帧：PASSIVE 能回填全部帧，TRUNCATE 则要等它读完。
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM filler").fetchone()
        request = SimpleNamespace(coordinator=False, run_write=lambda operation: operation())
        budget = StorageLaneBudget(None, None, time.monotonic() + 60)
        receipt = {"complete": True}
        started = time.monotonic()
        freed = history_retention._runtime_history_vacuum(repo, path, request, budget, receipt=receipt)
        elapsed = time.monotonic() - started
        assert elapsed < 5, elapsed
        # PASSIVE 已回填并截短主库；WAL 回绕留给读者走后的下一片。
        assert freed > 0
        assert os.stat(f"{path}-wal").st_size > 0
        reader.execute("COMMIT")
    finally:
        reader.close()
