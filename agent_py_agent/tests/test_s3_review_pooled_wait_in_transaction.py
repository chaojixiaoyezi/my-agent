"""S3 复审 D-P1-4：PooledSqlite 借连接在本线程持有事务时不进入容量等待；读借出里的事务也算"持有事务"。

旧实现里 PooledSqlite._acquire 被拒后直接进 FIFO 等待，不看本线程是否在事务里。生产路径：运行索引在
checkout(write=True) 的 BEGIN IMMEDIATE 事务里调用 stage_capacity_changes，再借投影库的池连接；容量紧张时
持着两把写锁和一个写事务等满 500 ms（wait_in_transaction 断言计数）。另外"事务内"判定只认写借出，
读借出里显式 BEGIN 或延迟写入的事务看不见。

锁定：
- 写借出里再借另一个库的池连接被拒：立即拒绝，拒绝上标 skipped_in_transaction，不计 wait_in_transaction。
- 读借出里显式 BEGIN 之后同样算持有事务、同样立即拒绝；事务结束后不再算。
- 不在事务里时照常排队等待别人归还。
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

_WAIT = 0.4


@pytest.fixture(autouse=True)
def one_per_database(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    # 同进程先跑过 Gateway 启动（如 test_s2w6）会留下画像上限；SQLite 含 WAL-reset 修复时它盖过下面的每库 1 条。
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", _WAIT)


def _counts():
    return health_metrics.SQLITE_ADMISSION.snapshot()


def _delta(before, label):
    return _counts().get(label, 0) - before.get(label, 0)


def _pool(path):
    return sqlite_pool.PooledSqlite(
        path, verify_open=lambda: sqlite3.connect(path, check_same_thread=False, cached_statements=0),
        ensure_schema=lambda db: None)


def _refused_quickly(pool):
    started = time.monotonic()
    with pytest.raises(RuntimeDatabaseDeferred) as refused:
        with pool.checkout(write=True):
            pass
    return refused.value, time.monotonic() - started


@pytest.mark.parametrize("holder", ["write_checkout", "read_checkout_begin"])
def test_pooled_checkout_inside_a_transaction_is_refused_without_waiting(tmp_path, holder):
    own, full = _pool(tmp_path / "own.sqlite"), _pool(tmp_path / "full.sqlite")
    blocker = sqlite_pool.reserve_sqlite_connection(tmp_path / "full.sqlite", fds=0)
    before = _counts()
    try:
        if holder == "write_checkout":
            with own.checkout(write=True):
                assert sqlite_pool.thread_holds_sqlite_transaction()
                refusal, elapsed = _refused_quickly(full)
        else:
            with own.checkout() as db:
                db.execute("BEGIN")
                db.execute("SELECT 1").fetchone()
                assert sqlite_pool.thread_holds_sqlite_transaction()
                refusal, elapsed = _refused_quickly(full)
                db.rollback()
                assert not sqlite_pool.thread_holds_sqlite_transaction()
    finally:
        blocker.release()
    assert refusal.reason == "sqlite_connection_capacity_database"
    assert getattr(refusal, "admission_wait", None) == "skipped_in_transaction" and elapsed < _WAIT / 2
    assert _delta(before, "skipped_in_transaction") == 1 and _delta(before, "wait_in_transaction") == 0
    assert not sqlite_pool.thread_holds_sqlite_transaction()


def test_pooled_checkout_outside_a_transaction_still_waits_for_a_release(tmp_path):
    full = _pool(tmp_path / "full.sqlite")
    blocker = sqlite_pool.reserve_sqlite_connection(tmp_path / "full.sqlite", fds=0)
    box = {}

    def borrow():
        with full.checkout(write=True) as db:
            box["value"] = db.execute("SELECT 7").fetchone()

    worker = threading.Thread(target=borrow)
    worker.start()
    time.sleep(0.1)
    assert worker.is_alive()  # 排队等待
    blocker.release()
    worker.join(5)
    assert box == {"value": (7,)}
