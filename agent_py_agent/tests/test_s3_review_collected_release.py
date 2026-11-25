"""S3 复审 D-P1-1：预算连接的回收兜底不在回收现场取账本锁或指标锁。

回收兜底（weakref.finalize、weakref 回调）在释放最后一个引用的线程上、任意求值检查点同步运行：循环 GC，
或 3.14t 偏置引用计数在属主线程合并时就地析构。那一刻该线程可能正持有 _CAPACITY.lock 或指标登记锁
（都不可重入）。旧实现在回收现场 ticket.release()，于是本线程自锁，此后整个进程的 SQLite 预约与 /status 都挂住。

锁定：
- 持账本锁的线程里触发回收兜底不挂住；额度由下一次预约在锁外归还，并计 budgeted_collected_unclosed。
- 预约途中（账本锁内）跑了一次 GC、回收了没关的预算连接：预约照常完成，额度随后归还，不泄漏。
- 持指标登记锁的新线程里触发回收兜底不挂住。
- SQLAlchemy 存储后端：连接属主被回收时的关闭回调同样只排队，由下一次预约在锁外关闭物理连接并归还额度。

旧实现下这些场景会让测试线程永久自锁；测试只让它锁住测试自己换上的账本与登记锁，不影响别的测试。
"""
from __future__ import annotations

import gc
import threading

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics

_KEEP_ALIVE = []


@pytest.fixture(autouse=True)
def private_ledger(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())


def _collected_count():
    return health_metrics.SQLITE_ADMISSION.snapshot().get("budgeted_collected_unclosed", 0)


def _finishes(target, seconds=2.0):
    done = threading.Event()

    def run():
        target()
        done.set()

    threading.Thread(target=run, daemon=True).start()
    return done.wait(seconds)


# (1) 回收兜底恰好落在本线程的账本锁临界区里：不挂住；下一次预约在锁外归还并计数。
def test_collected_release_inside_the_ledger_lock_does_not_deadlock(tmp_path):
    path = tmp_path / "leak.sqlite"
    ticket = sqlite_pool.reserve_sqlite_connection(path, fds=0)
    ticket.opened()
    before = _collected_count()

    def collect_inside_the_lock():
        with sqlite_pool._CAPACITY.lock:
            sqlite_pool._release_collected(ticket)

    assert _finishes(collect_inside_the_lock), "collected release self-deadlocked on the ledger lock"
    assert ticket.state == "open"  # 回收现场只排队
    sqlite_pool.reserve_sqlite_connection(path, fds=0).release()
    assert ticket.state == "released"
    assert _collected_count() == before + 1


# (2) 预约在账本锁内跑了一次 GC，回收了一条没关的预算连接：预约照常完成，额度随后归还。
@pytest.mark.filterwarnings("ignore::ResourceWarning", "ignore::pytest.PytestUnraisableExceptionWarning")
def test_gc_inside_a_reservation_collecting_an_unclosed_connection_completes(tmp_path, monkeypatch):
    leaked_path, other = tmp_path / "leaked.sqlite", tmp_path / "other.sqlite"
    connection = sqlite_pool.open_budgeted_sqlite(leaked_path)
    leaked = connection._capacity_ticket
    holder = [connection]
    holder.append(holder)  # 只有循环 GC 才回收得了它
    del connection, holder
    original = sqlite_pool._CapacityLedger._refusal
    fired = []

    def refusal_with_gc(self, *args, **kwargs):
        if not fired:
            fired.append(True)
            gc.collect()  # 本线程正持账本锁：等同于临界区里的求值检查点上跑了 GC
        return original(self, *args, **kwargs)

    monkeypatch.setattr(sqlite_pool._CapacityLedger, "_refusal", refusal_with_gc)
    admitted = []
    assert _finishes(lambda: admitted.append(sqlite_pool.reserve_sqlite_connection(other, fds=0))), \
        "GC inside the ledger lock self-deadlocked"
    assert fired and admitted
    admitted[0].release()
    sqlite_pool.reserve_sqlite_connection(other, fds=0).release()
    assert leaked.state == "released"


# (3) 新线程（首次记指标要登记格子）持指标登记锁时触发回收兜底：不挂住。
def test_collected_release_inside_the_metric_registry_lock_does_not_deadlock(tmp_path, monkeypatch):
    monkeypatch.setattr(health_metrics, "_REGISTRY_LOCK", threading.Lock())
    ticket = sqlite_pool.reserve_sqlite_connection(tmp_path / "metrics.sqlite", fds=0)

    def collect_inside_the_registry_lock():
        with health_metrics._REGISTRY_LOCK:
            sqlite_pool._release_collected(ticket)

    assert _finishes(collect_inside_the_registry_lock), "collected release self-deadlocked on the metric registry lock"
    sqlite_pool.drain_collected_releases()
    assert ticket.state == "released"


# (4) SQLAlchemy 存储后端：属主回收回调落在持账本锁的线程里时只排队；下一次预约关闭物理连接并归还额度。
def test_storage_backend_owner_collected_close_is_deferred(tmp_path):
    pytest.importorskip("sqlalchemy")
    from agent_py_agent.agent.storage_backend import StorageBackend

    backend = StorageBackend.for_path(tmp_path / "store.sqlite")
    capacity = backend.engine.dialect.do_close.__self__
    raw = backend.engine.raw_connection()
    # 旧实现会让回调线程永久持有这个后端的锁；留住引用，免得之后别处的 GC 回收它时撞上那把锁。
    _KEEP_ALIVE.append((backend, raw))
    (identity, record), = capacity.records.items()
    callback = record.owner.__callback__

    def collect_inside_the_lock():
        with sqlite_pool._CAPACITY.lock:
            callback(record.owner)  # 等同于属主在这一刻被回收

    assert _finishes(collect_inside_the_lock), "owner-collected close self-deadlocked on the ledger lock"
    try:
        assert identity in capacity.records and record.capacity.state == "open"
        sqlite_pool.reserve_sqlite_connection(tmp_path / "next.sqlite", fds=0).release()
        assert identity not in capacity.records and record.capacity.state == "released"
    finally:
        raw.invalidate()
        backend.engine.dispose()
