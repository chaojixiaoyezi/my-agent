"""S3 复审 D-P1-3：每库原因的等待者入睡前只看本库的进展，不被别的库的归还反复叫醒空转。

旧实现入睡前比较的是全局序号：尝试与入睡之间只要任何库有一次归还就立即返回"有进展"，队头重试、再被拒、
再看全局序号……多库高频归还时几乎每次都不睡，空转着反复抢账本锁直到等待上限。

锁定（每库上限 1）：库 A 被占满、队头在等；8 个线程不停地在别的库上预约又归还 0.3 s。队头在 A 上被拒的次数
保持个位数（入队前两次 + 入 FIFO 一次），A 一归还即准入。
"""
from __future__ import annotations

import threading
import time

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics

_REFUSED = "attempt_refused:sqlite_connection_capacity_database"


@pytest.fixture(autouse=True)
def one_per_database(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", 3.0)


def _refused():
    return health_metrics.SQLITE_ADMISSION.snapshot().get(_REFUSED, 0)


# 函数用途: 挑 8 个与 A 不同格的库（同格只会多几次无害的重试，这里排除掉，让计数确定）。
def _other_databases(tmp_path, busy):
    stripe = getattr(sqlite_pool, "_progress_stripe", None)
    chosen = []
    for index in range(64):
        path = tmp_path / f"churn-{index}.sqlite"
        if stripe is None or stripe(sqlite_pool._absolute(path)) != stripe(sqlite_pool._absolute(busy)):
            chosen.append(path)
        if len(chosen) == 8:
            return chosen
    raise AssertionError("no churn databases outside the waiter's stripe")


def test_waiter_on_one_database_does_not_spin_on_other_databases_releases(tmp_path):
    busy = tmp_path / "busy.sqlite"
    blocker = sqlite_pool.reserve_sqlite_connection(busy, fds=0)
    before = _refused()
    admitted = []
    waiter = threading.Thread(target=lambda: admitted.append(sqlite_pool.reserve_sqlite_connection_waiting(busy)))
    waiter.start()
    stop = threading.Event()

    def churn(path):
        while not stop.is_set():
            sqlite_pool.reserve_sqlite_connection(path, fds=0).release()

    churners = [threading.Thread(target=churn, args=(path,)) for path in _other_databases(tmp_path, busy)]
    for thread in churners:
        thread.start()
    time.sleep(0.3)
    stop.set()
    for thread in churners:
        thread.join(5)
    refused = _refused() - before
    assert waiter.is_alive() and not admitted  # 仍在等 A
    blocker.release()
    waiter.join(5)
    assert admitted, "the waiter was not admitted after the release"
    admitted[0].release()
    assert refused <= 4, refused


def test_reserve_sqlite_connection_waiting_honors_updated_wait_limit(tmp_path):
    """未显式传 wait_seconds 时应实时读取 SQLITE_POOLED_CAPACITY_WAIT_SECONDS，而非卡在导入期默认值 0.5 s。"""
    busy = tmp_path / "busy-dynamic-wait.sqlite"
    blocker = sqlite_pool.reserve_sqlite_connection(busy, fds=0)
    admitted = []
    waiter = threading.Thread(target=lambda: admitted.append(sqlite_pool.reserve_sqlite_connection_waiting(busy)))
    waiter.start()
    time.sleep(0.65)
    assert waiter.is_alive() and not admitted
    blocker.release()
    waiter.join(5)
    assert admitted, "the waiter timed out early instead of honoring updated SQLITE_POOLED_CAPACITY_WAIT_SECONDS"
    admitted[0].release()
