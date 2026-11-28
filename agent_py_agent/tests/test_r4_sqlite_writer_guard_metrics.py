import errno
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.gateway_parts import status_health
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics


@pytest.fixture(autouse=True)
def _fresh_guard_percentiles(monkeypatch):
    for name in ("SQLITE_WRITER_GUARD_WAIT", "SQLITE_WRITER_GUARD_HOLD", "SQLITE_WRITER_GUARD_REFUSED"):
        original = getattr(health_metrics, name)
        monkeypatch.setattr(health_metrics, name, health_metrics.WindowedHistogram(name, window_seconds=original.window_seconds))


def _pool(path):
    path.parent.mkdir()
    return sqlite_pool.PooledSqlite(
        path, verify_open=lambda: sqlite3.connect(path, check_same_thread=False, cached_statements=0),
        ensure_schema=lambda db: db.execute("CREATE TABLE IF NOT EXISTS facts (value INTEGER)").close(),
    )


def test_writer_guard_refusal_owner_separation_and_release(tmp_path, request):
    first = _pool(tmp_path / "private-account-a" / "metrics.db")
    second = _pool(tmp_path / "private-account-b" / "metrics.db")
    request.addfinalizer(first.bump_generation)
    request.addfinalizer(second.bump_generation)
    first_label = status_health._label(first.path)
    second_label = status_health._label(second.path)
    assert first_label != second_label
    acquired = threading.Event()
    release = threading.Event()

    def hold():
        with first.checkout(write=True) as db:
            db.execute("INSERT INTO facts VALUES (1)").close()
            acquired.set()
            assert release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as workers:
        holder = workers.submit(hold)
        try:
            assert acquired.wait(10)
            with sqlite_pool.nonblocking_sqlite_checkout(), pytest.raises(BlockingIOError) as error:
                with first.checkout(write=True):
                    pytest.fail("a refused transaction entered its body")
            assert error.value.errno == errno.EWOULDBLOCK
            with pytest.raises(LookupError, match="body rollback"):
                with second.checkout(write=True) as db:
                    db.execute("INSERT INTO facts VALUES (2)").close()
                    raise LookupError("body rollback")
            rows = status_health._sqlite_summary()["writer_guard_by_db"]["top"]
            assert rows[first_label]["failed_wait"]["count"] == 1
            assert rows[first_label]["hold"] is None
            assert rows[second_label]["failed_wait"] is None
            assert rows[second_label]["hold"]["count"] == 1
        finally:
            release.set()
        holder.result(10)
    with second.checkout(write=True) as db:
        assert db.execute("SELECT COUNT(*) FROM facts").fetchone() == (0,)
    with first.checkout() as db:
        assert db.execute("SELECT value FROM facts").fetchone() == (1,)
    report = status_health._sqlite_summary()["writer_guard_by_db"]
    first_row, second_row = (report["top"][key] for key in (first_label, second_label))
    assert first_row["wait"]["count"] == first_row["hold"]["count"] == first_row["failed_wait"]["count"] == 1
    assert second_row["hold"]["count"] == second_row["wait"]["count"] == 2
    assert second_row["failed_wait"] is None
    for row in (first_row["hold"], first_row["failed_wait"], second_row["wait"]):
        assert 0 <= row["p50_ms"] <= row["p95_ms"] <= row["max_ms"]
    assert str(tmp_path) not in json.dumps(report)


def test_writer_guard_reports_wait_and_hold_in_milliseconds(tmp_path, monkeypatch):
    pool = _pool(tmp_path / "private-account" / "metrics.db")
    _, state = pool._state()
    native = state.writer
    attempted, entered, release = threading.Event(), threading.Event(), threading.Event()
    now = [100.0]
    monkeypatch.setattr(health_metrics, "monotonic", lambda: now[0])

    class ObservedWriter:
        def acquire(self, **kwargs):
            attempted.set()
            return native.acquire(**kwargs)

        def release(self):
            native.release()

    monkeypatch.setattr(state, "writer", ObservedWriter())

    def worker():
        with pool._writer_guard(state):
            entered.set()
            assert release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as workers:
        try:
            with native:
                future = workers.submit(worker)
                assert attempted.wait(10)
                now[0] += 0.25
            assert entered.wait(10)
            now[0] += 0.5
        finally:
            release.set()
        future.result(10)
    row = status_health._sqlite_summary()["writer_guard_by_db"]["top"][status_health._label(pool.path)]
    assert row["wait"]["max_ms"] == 250
    assert row["hold"]["max_ms"] == 500
    assert row["failed_wait"] is None
