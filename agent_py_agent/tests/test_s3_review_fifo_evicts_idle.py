"""S3 复审 D-P1-2：FIFO 等待里每次被拒都先回收一条闲置连接，再决定睡不睡。

旧实现只在入队之前回收一次闲置连接。排队期间别人归还的池连接（keep=True）进的是共享空闲栈，额度并没有还；
被唤醒的队头重试仍被拒，又去睡，直到等满 500 ms 以原原因拒绝，而那条闲置连接一直在栈里。

锁定（每库上限 1）：
- 普通路径（open_budgeted_sqlite）排在队头时，占着唯一额度的池借出归还到空闲栈：队头回收它并随即准入。
- 池借出（PooledSqlite）排在队头时，同库另一个池的借出归还到它自己的空闲栈：队头回收它并随即准入。
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from agent_py_agent.agent.io import sqlite_pool

_WAIT = 0.4


@pytest.fixture(autouse=True)
def one_per_database(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", _WAIT)


def _pool(path):
    return sqlite_pool.PooledSqlite(
        path, verify_open=lambda: sqlite3.connect(path, check_same_thread=False, cached_statements=0),
        ensure_schema=lambda db: None)


def _in_thread(target):
    box = {}

    def run():
        started = time.monotonic()
        try:
            box["value"] = target()
        except BaseException as error:  # noqa: BLE001 - 交给主线程断言
            box["error"] = error
        box["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=run)
    thread.start()
    return thread, box


# 函数用途: 另一个线程借出 pool 的写连接并一直占着，直到 release 置位后归还（keep=True，回到空闲栈）。
def _held_checkout(pool):
    holding, release = threading.Event(), threading.Event()

    def hold():
        with pool.checkout(write=True) as db:
            db.execute("SELECT 1").fetchone()
            holding.set()
            assert release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holding.wait(5)
    return holder, release


def _released_into_idle_then_admitted(waiter, pool):
    holder, release = _held_checkout(pool)
    thread, box = _in_thread(waiter)
    time.sleep(0.1)
    assert thread.is_alive()  # 排在队头等待
    release.set()  # 借出归还到空闲栈，额度仍被占着
    holder.join(5)
    thread.join(5)
    return box


def test_ordinary_fifo_head_evicts_a_checkout_returned_to_the_idle_stack(tmp_path):
    path = tmp_path / "shared.sqlite"
    pool = _pool(path)
    box = _released_into_idle_then_admitted(lambda: sqlite_pool.open_budgeted_sqlite(path).close() or "opened", pool)
    assert box.get("value") == "opened", box
    assert box["elapsed"] < _WAIT  # 没有等满等待上限


def test_pooled_fifo_head_evicts_another_pools_idle_connection(tmp_path):
    path = tmp_path / "two-pools.sqlite"
    first, second = _pool(path), _pool(path)

    def borrow():
        with second.checkout() as db:
            return db.execute("SELECT 5").fetchone()

    box = _released_into_idle_then_admitted(borrow, first)
    assert box.get("value") == (5,), box
    assert box["elapsed"] < _WAIT
