"""同一费用写者只借一条物理连接，批次之间没有写事务。"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.llm_scale import cost_ledger


@pytest.fixture
def writers(monkeypatch):
    stop = threading.Event()
    monkeypatch.setattr(cost_ledger, "_WRITERS_STOP", stop)
    threads = []
    yield threads
    cost_ledger._stop_writers_at_exit()
    for worker in threads:
        worker.join(5)
        assert not worker.is_alive()


def _populated_ledger(path, n):
    ledger = cost_ledger.CostLedger(database=path)
    with ledger._connect() as db, db:
        db.executemany("INSERT INTO cost_totals VALUES(?, '', 1)", ((str(i),) for i in range(n)))
    return ledger


@pytest.mark.parametrize("n", (4500, 45000))
@pytest.mark.parametrize("tenant", ("local/main", "providers/feishu/users/meter"))
def test_one_checkout_per_writer_with_live_peer(tmp_path, monkeypatch, writers, n, tenant):
    path = tmp_path / "charges.db"
    ledger = _populated_ledger(path, n)
    opened, closed = [], []
    borrow = sqlite_pool.open_budgeted_sqlite

    def observe(path, **options):
        db = borrow(path, **options)
        opened.append(threading.current_thread())
        close = db.close

        def release():
            closed.append(threading.current_thread())
            close()

        db.close = release
        return db

    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", observe)
    for i in range(12):
        ledger.record(1, tenant=tenant)
        assert ledger.flush(timeout=5)
        if i == 0:
            writers.append(ledger._writer)
            # 另一进程既能看见已交批次，也能在该写者空等时插入自己的批次。
            subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger
book = CostLedger(database=Path(sys.argv[1]))
assert book.total_cost() == 1
book.record(3, tenant=sys.argv[2])
assert book.flush(timeout=5)
""", str(path), tenant], check=True, timeout=30)
    assert opened == writers and not closed
    assert ledger.coverage()["process_persistence_errors"] == 0
    cost_ledger._stop_writers_at_exit()
    writers[0].join(5)
    assert closed == writers
    wal = Path(f"{path}-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    assert ledger.total_cost() == ledger.tenant_cost(tenant) == 15


@pytest.mark.parametrize("n", (4500, 45000))
@pytest.mark.parametrize("tenant", ("local/main", "providers/feishu/users/meter"))
def test_replace_before_write_and_uncertain_commit(tmp_path, monkeypatch, writers, n, tenant):
    path = tmp_path / "charges.db"
    ledger = _populated_ledger(path, n)
    ledger.record(2, tenant=tenant)
    assert ledger.flush(timeout=5)
    writers.append(ledger._writer)

    replacement = tmp_path / "next.db"
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(replacement)) as target:
        assert source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        source.backup(target)
    replacement.replace(path)
    ledger.record(3, tenant=tenant)
    assert ledger.flush(timeout=5)
    assert ledger._writer is writers[0]
    assert ledger.total_cost() == ledger.tenant_cost(tenant) == 5
    assert ledger.coverage()["process_persistence_errors"] == 0

    persist = ledger._persist

    def lost_confirmation(batch):
        persist(batch)
        raise sqlite3.OperationalError("已落账但提交回执丢失")

    monkeypatch.setattr(ledger, "_persist", lost_confirmation)
    ledger.record(7, tenant=tenant)
    assert ledger.flush(timeout=5)
    monkeypatch.setattr(ledger, "_persist", persist)
    ledger.record(11, tenant=tenant)
    assert ledger.flush(timeout=5)
    assert ledger.total_cost() == ledger.tenant_cost(tenant) == 23
    assert ledger.coverage()["process_persistence_errors"] == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT sum(usd) FROM cost_totals WHERE tenant=? AND day<>''", (tenant,)).fetchone() == (23,)


@pytest.mark.parametrize("n", (4500, 45000))
@pytest.mark.parametrize("tenant", ("local/main", "providers/feishu/users/meter"))
@pytest.mark.parametrize("during", (False, True))
def test_crashed_writer_releases_registration(tmp_path, monkeypatch, writers, n, tenant, during):
    ledger = _populated_ledger(tmp_path / "charges.db", n)
    persist = ledger._persist
    entered = threading.Event()
    release = threading.Event()
    crashes = []
    batches = []

    def fail_first(batch):
        batches.append((threading.current_thread(), sum(batch.values())))
        if len(batches) == 1:
            entered.set()
            assert release.wait(5)
            raise MemoryError("费用写入中断")
        persist(batch)

    monkeypatch.setattr(ledger, "_persist", fail_first)
    monkeypatch.setattr(threading, "excepthook", lambda error: crashes.append(error.exc_type))
    ledger.record(2, tenant=tenant)
    writers.append(ledger._writer)
    try:
        assert entered.wait(5)
        if during:
            ledger.record(3, tenant=tenant)
    finally:
        release.set()
    writers[0].join(5)
    assert crashes == [MemoryError]
    assert ledger._writer is not writers[0]
    if not during:
        assert ledger._writer is None
        assert ledger not in cost_ledger._LIVE_LEDGERS
        ledger.record(3, tenant=tenant)
    writers.append(ledger._writer)
    assert ledger.flush(timeout=5)
    assert batches == [(writers[0], 2), (writers[1], 3)]
    assert ledger.total_cost() == ledger.tenant_cost(tenant) == 3
    coverage = ledger.coverage()
    assert coverage["process_persistence_errors"] == 1
    assert coverage["last_persistence_error_code"] == "MemoryError"
    assert coverage["pending_records"] == 0


def test_recheck_parent_sidefiles_and_schema_between_batches(tmp_path, writers):
    path = tmp_path / "private" / "charges.db"
    ledger = cost_ledger.CostLedger(database=path)

    def write(expected_errors):
        ledger.record(1, tenant="local/main")
        assert ledger.flush(timeout=5)
        assert ledger.coverage()["process_persistence_errors"] == expected_errors

    write(0)
    writers.append(ledger._writer)
    with closing(sqlite3.connect(path)) as peer:
        peer.execute("PRAGMA user_version=2")
        write(1)
        peer.execute("PRAGMA user_version=1")
    write(1)
    bad = Path(f"{path}-journal")
    bad.mkdir()
    write(2)
    bad.rmdir()
    write(2)
    moved = path.parent.rename(tmp_path / "moved")
    path.parent.symlink_to(moved)
    write(3)
    path.parent.unlink()
    moved.rename(path.parent)
    write(3)
    assert ledger.total_cost() == 4


def test_abrupt_exit_after_flush_preserves_committed_batch(tmp_path):
    path = tmp_path / "charges.db"
    subprocess.run([sys.executable, "-c", """
import os, sys
from pathlib import Path
from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger
book = CostLedger(database=Path(sys.argv[1]))
for tenant in ('local/main', 'providers/feishu/users/meter'):
    book.record(2.5, tenant=tenant)
    assert book.flush(timeout=5)
os._exit(0)
""", str(path)], check=True, timeout=30)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT usd FROM cost_totals WHERE day='' ORDER BY tenant").fetchall() == [
            (5.0,), (2.5,), (2.5,),
        ]
