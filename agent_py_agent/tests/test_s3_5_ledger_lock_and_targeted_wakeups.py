"""S3-5：容量账本锁内不列 /dev/fd，归还只唤醒相关的等待者。

锁定：
- FD 校准（列 /dev/fd）在账本锁外进行；一个线程测量期间，其他线程不需要测量的预约与归还不被阻塞。
- 离软限过近时，以请求之后的一次测量为准（与旧行为一致），过期的高估不会造成误拒。
- 每库上限的等待者只被同库的归还唤醒，无关库的归还不再让它反复重试；进程级上限的等待者仍被任意归还唤醒。
- 校准与估算相差超过 FD 预留时计 fd_estimate_drift；账本锁持有时长按 reserve / release 公布在 /status。
"""
from __future__ import annotations

import threading
import time

import pytest

from agent_py_agent.agent.gateway_parts import status_health
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

_WAIT = 2.0


# 函数用途: 独立账本；FD 软限放宽（除非用例另设）；等待上限放宽到 _WAIT，便于区分“被唤醒”与“到期重试”。
@pytest.fixture(autouse=True)
def ledger(monkeypatch):
    fresh = sqlite_pool._CapacityLedger()
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", fresh)
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 100_000)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", _WAIT)
    return fresh


def _in_thread(target):
    box = {}

    def run():
        started = time.monotonic()
        try:
            box["value"] = target()
        except BaseException as error:  # noqa: BLE001 - 交给主线程断言
            box["error"] = error
        box["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def _wait_until_queued(ledger):
    deadline = time.monotonic() + 5
    while not ledger.waiters and time.monotonic() < deadline:
        time.sleep(0.001)
    assert ledger.waiters


def _count_refusals(monkeypatch, ledger, database):
    seen = []
    reserve = ledger.reserve

    def counting(ticket, *args):
        refusal = reserve(ticket, *args)
        if refusal and ticket.database == sqlite_pool._absolute(database):
            seen.append(refusal)
        return refusal

    monkeypatch.setattr(ledger, "reserve", counting)
    return seen


def test_fd_listing_runs_outside_the_ledger_lock(tmp_path, monkeypatch, ledger):
    locked = []
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: locked.append(ledger.lock.locked()) or list(range(10)))
    sqlite_pool.reserve_sqlite_connection(tmp_path / "a.sqlite").release()
    sqlite_pool.reserve_sqlite_connection(tmp_path / "b.sqlite").release()  # 采样周期内复用，不再列目录
    assert locked == [False]


def test_slow_listing_does_not_block_other_ledger_operations(tmp_path, monkeypatch, ledger):
    listing, finish = threading.Event(), threading.Event()

    def slow_listing():
        listing.set()
        finish.wait(10)
        return list(range(10))

    monkeypatch.setattr(sqlite_pool, "_open_fds", slow_listing)
    measuring, measured = _in_thread(lambda: sqlite_pool.reserve_sqlite_connection(tmp_path / "a.sqlite"))
    try:
        assert listing.wait(5)
        other, done = _in_thread(lambda: sqlite_pool.reserve_sqlite_connection(tmp_path / "b.sqlite", fds=0).release())
        other.join(1.0)
        assert not other.is_alive() and "error" not in done, done
    finally:
        finish.set()
        measuring.join(5)
    measured["value"].release()


@pytest.mark.parametrize(("actual", "admitted"), [(100, True), (990, False)])
def test_near_the_soft_limit_the_decision_uses_a_measurement_taken_after_the_request(
        tmp_path, monkeypatch, ledger, actual, admitted):
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 1000)
    monkeypatch.setattr(sqlite_pool, "FD_SAMPLE_INTERVAL_SECONDS", 60)
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: list(range(actual)))
    ledger.fd_sample = (sqlite_pool._now(), 950, 0)  # 较早的高估样本，仍在采样周期内；按它判定会拒绝
    time.sleep(0.01)
    if admitted:
        sqlite_pool.reserve_sqlite_connection(tmp_path / "near.sqlite").release()
    else:
        with pytest.raises(RuntimeDatabaseDeferred, match="fd_reserve_exhausted"):
            sqlite_pool.reserve_sqlite_connection(tmp_path / "near.sqlite")
    assert ledger.fd_sample[1] == actual


def test_database_waiter_is_not_woken_by_releases_of_other_databases(tmp_path, monkeypatch, ledger):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    busy, other = tmp_path / "busy.sqlite", tmp_path / "other.sqlite"
    refusals = _count_refusals(monkeypatch, ledger, busy)
    holder = sqlite_pool.reserve_sqlite_connection(busy, fds=0)
    waiter, box = _in_thread(lambda: sqlite_pool.reserve_sqlite_connection_waiting(busy, wait_seconds=_WAIT))
    try:
        _wait_until_queued(ledger)
        time.sleep(0.05)
        before = len(refusals)
        for _ in range(100):
            sqlite_pool.reserve_sqlite_connection(other, fds=0).release()
            time.sleep(0.001)
        unrelated_retries = len(refusals) - before
    finally:
        holder.release()
    waiter.join(5)
    box["value"].release()
    # 旧实现每次无关归还都唤醒队头重试（约 100 次）；现在只在尝试与入睡之间恰好有归还时多试一次。
    assert unrelated_retries <= 10, unrelated_retries


def test_process_limit_waiter_is_woken_by_a_release_of_another_database(tmp_path, monkeypatch, ledger):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_PROCESS_COUNT", 1)
    holder = sqlite_pool.reserve_sqlite_connection(tmp_path / "held.sqlite", fds=0)
    waiter, box = _in_thread(lambda: sqlite_pool.reserve_sqlite_connection_waiting(
        tmp_path / "wanted.sqlite", wait_seconds=_WAIT))
    _wait_until_queued(ledger)
    time.sleep(0.05)
    released_at = time.monotonic()
    holder.release()
    waiter.join(5)
    assert "value" in box, box
    box["value"].release()
    assert time.monotonic() - released_at < _WAIT / 4  # 被归还唤醒，而不是等到期限再重试


def test_calibration_drift_beyond_the_reserve_is_counted(monkeypatch, ledger):
    counts = iter([100, 100 + sqlite_pool.SQLITE_FD_RESERVE_COUNT + 1])
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: list(range(next(counts))))
    before = health_metrics.SQLITE_ADMISSION.snapshot().get("fd_estimate_drift", 0)
    ledger.calibrate(sqlite_pool._now())
    ledger.calibrate(sqlite_pool._now())
    assert health_metrics.SQLITE_ADMISSION.snapshot().get("fd_estimate_drift", 0) - before == 1
    assert ledger.fd_sample[1] == 100 + sqlite_pool.SQLITE_FD_RESERVE_COUNT + 1


def test_ledger_hold_time_is_published(tmp_path):
    before = health_metrics.SQLITE_LEDGER_HOLD.snapshot()
    sqlite_pool.reserve_sqlite_connection(tmp_path / "a.sqlite", fds=0).release()
    published = status_health._sqlite_summary()["ledger_hold"]
    for operation in ("reserve", "release"):
        assert published[operation]["count"] - before.get(operation, {}).get("count", 0) >= 1
        assert published[operation]["p99_ms"] is not None
