"""S3-7：PooledSqlite 的空闲连接跨线程共享，优先复用。

锁定：
- 一个线程归还的连接由下一个线程直接复用，不再按线程各开一条；短命线程轮流借用只打开一条连接；后进先出。
- 归还时复位上一个借用者留下的状态：行/文本工厂恢复为打开时的值，授权与进度回调清空，借用期间的游标关闭。
- 复位失败的连接不放回，物理关闭之后才归还额度。
- 空闲超时退役与代次失效照常作用于栈里的连接，之后的借用重新打开。
"""
from __future__ import annotations

import sqlite3
import threading

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_connection import TrackedSQLiteConnection


# LLM: Q-26：进程级 SQLite 缓存额度与跨线程停放栈在同一进程的测试之间共用；先跑的测试留下的闲置连接会占满缓存名额
#   （本文件的连接归还时就不再缓存），也会混进退役计数。每个用例开始前按闲置期限到期回收一遍。
# 函数用途: 用例开始前回收同进程别的测试留下的闲置与停放连接。
@pytest.fixture(autouse=True)
def _retire_leftover_idle_connections():
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)


# 函数用途: 独立的登记表与容量账本，统计真实打开次数。
@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", sqlite_pool._Registry())
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    path = tmp_path / "shared.sqlite"
    opens = []

    def open_db():
        opens.append(path)
        return sqlite3.connect(path, check_same_thread=False, cached_statements=0, factory=TrackedSQLiteConnection)

    pooled = sqlite_pool.PooledSqlite(path, verify_open=open_db, ensure_schema=lambda db: db.execute(
        "CREATE TABLE IF NOT EXISTS proof(value INTEGER)"))
    pooled.opens = opens
    yield pooled
    sqlite_pool.invalidate(path)


def _in_thread(target):
    box = {}

    def run():
        box["value"] = target()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    return box["value"]


def _borrow(pool, use=None):
    with pool.checkout() as db:
        result = use(db) if use else None
        return db, result


def test_a_connection_returned_by_one_thread_is_reused_by_the_next(pool):
    first, _ = _in_thread(lambda: _borrow(pool))
    second, _ = _in_thread(lambda: _borrow(pool))
    assert second is first and len(pool.opens) == 1


def test_short_lived_threads_share_one_connection(pool):
    for _ in range(40):
        _in_thread(lambda: _borrow(pool, lambda db: db.execute("SELECT 1").fetchone()))
    assert len(pool.opens) == 1
    assert sqlite_pool.sqlite_health_snapshot()["by_db"][str(pool.path)]["idle"] == 1


def test_the_most_recently_returned_connection_is_reused_first(pool):
    with pool.checkout() as outer:
        with pool.checkout() as inner:
            assert inner is not outer
    # 后进先出：最近归还的 outer 先被复用，较早归还的 inner 留在栈底，负载下降时先按空闲超时退役。
    again, _ = _borrow(pool)
    assert again is outer and len(pool.opens) == 2


def test_the_next_borrower_does_not_inherit_factories_handlers_or_cursors(pool):
    def dirty(db):
        db.row_factory = sqlite3.Row
        db.text_factory = bytes
        db.set_authorizer(lambda *args: sqlite3.SQLITE_DENY)
        db.set_progress_handler(lambda: 1, 1)
        return db.cursor()

    first, cursor = _in_thread(lambda: _borrow(pool, dirty))

    def clean(db):
        db.execute("INSERT INTO proof VALUES (7)")
        return db.execute("SELECT value, 'text' FROM proof").fetchone()

    second, row = _in_thread(lambda: _borrow(pool, clean))
    assert second is first
    assert row == (7, "text") and type(row) is tuple
    with pytest.raises(sqlite3.ProgrammingError):
        cursor.execute("SELECT 1")


def test_a_connection_that_cannot_be_reset_is_closed_before_its_capacity_returns(pool, monkeypatch):
    released = []
    first, _ = _borrow(pool)
    (entry,) = sqlite_pool._REGISTRY.entries[pool.path]
    original = entry.capacity.release

    def observe_release():
        released.append(sqlite_pool.physical_sqlite_close_confirmed(first))
        original()

    monkeypatch.setattr(entry.capacity, "release", observe_release)
    monkeypatch.setattr(sqlite_pool.PooledSqlite, "_reset_for_reuse", staticmethod(lambda entry: False))
    _borrow(pool)
    assert released == [True]
    assert pool.path not in sqlite_pool._REGISTRY.entries and not sqlite_pool._REGISTRY.idle
    monkeypatch.undo()
    second, _ = _borrow(pool)
    assert second is not first and len(pool.opens) == 2


@pytest.mark.parametrize("retire", ["idle_timeout", "generation"])
def test_retired_idle_connections_leave_the_stack(pool, retire):
    first, _ = _borrow(pool)
    if retire == "idle_timeout":
        retired = sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)
        assert retired == 1
    else:
        pool.bump_generation()
    assert not sqlite_pool._REGISTRY.idle
    second, _ = _borrow(pool)
    assert second is not first and len(pool.opens) == 2
