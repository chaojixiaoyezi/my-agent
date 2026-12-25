"""S5-10 第一步：按物理库的最近窗口写等待 / 写持有（真实写路径：运行库、私有投影库、入站账本、池化写借用）。"""
from __future__ import annotations

import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import status_health as status_health_module
from agent_py_agent.agent.gateway_parts.inbox_fairness import GatewayInboxPolicy
from agent_py_agent.agent.gateway_parts.io import write_gateway_request
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.observability.health_metrics import WindowedHistogram
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.test_takeover_l05_inbox_fairness import _payload

# 被强制持锁的秒数；断言只要求等待不短于它的八成，避免调度抖动误报。
FORCED_HOLD_SECONDS = 0.25


@pytest.fixture
def db_windows(monkeypatch):
    windows = SimpleNamespace(
        wait=WindowedHistogram("sqlite_db_write_wait_test", window_seconds=60.0, max_labels=64),
        hold=WindowedHistogram("sqlite_db_write_hold_test", window_seconds=60.0, max_labels=64))
    monkeypatch.setattr(health_metrics, "SQLITE_DB_WRITE_WAIT", windows.wait)
    monkeypatch.setattr(health_metrics, "SQLITE_DB_WRITE_HOLD", windows.hold)
    return windows


def _hold_write_lock(path, held, release):
    holder = sqlite3.connect(path, timeout=5)
    try:
        holder.execute("BEGIN IMMEDIATE")
        held.set()
        release.wait(5)
        holder.commit()
    finally:
        holder.close()


def test_runtime_db_begin_immediate_wait_is_recorded_per_physical_database(tmp_path, db_windows):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    key = str(repo.db_path)
    before = db_windows.wait.snapshot(labels=(key,))[key]["count"]
    with repo.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('s5_10_probe', '1')")
    assert db_windows.wait.snapshot()[key]["count"] == before + 1
    held, release = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_write_lock, args=(repo.db_path, held, release))
    holder.start()
    timer: threading.Timer | None = None
    try:
        assert held.wait(5)
        with repo._runtime_connection() as conn:
            timer = threading.Timer(FORCED_HOLD_SECONDS, release.set)
            timer.start()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('s5_10_probe', '2')")
            conn.commit()
    finally:
        if timer is not None:
            timer.cancel()
        release.set()
        holder.join(5)
    wait = db_windows.wait.snapshot()[key]
    assert wait["count"] == before + 2
    assert wait["max_ms"] >= FORCED_HOLD_SECONDS * 800
    assert wait["p95_ms"] == wait["max_ms"]
    # 运行库的提交点不经栅栏，不记写持有。
    assert key not in db_windows.hold.snapshot()


def test_projection_writer_queue_wait_and_hold_are_recorded(tmp_path, db_windows):
    root = tmp_path / "proj"
    root.mkdir(mode=0o700)
    path = root / "probe.sqlite3"
    key = str(path.absolute())
    held = threading.Event()

    def holder():
        with private_projection_connection(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS t (x)")
            held.set()
            time.sleep(FORCED_HOLD_SECONDS)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(5)
        with private_projection_connection(path, deadline=time.monotonic() + 5) as db:
            db.execute("INSERT INTO t VALUES (1)")
    finally:
        thread.join(5)
    wait, hold = db_windows.wait.snapshot()[key], db_windows.hold.snapshot()[key]
    assert (wait["count"], hold["count"]) == (2, 2)
    assert wait["max_ms"] >= FORCED_HOLD_SECONDS * 800
    assert hold["max_ms"] >= FORCED_HOLD_SECONDS * 1000


def test_inbox_admission_wait_is_recorded_on_the_shared_ledger(tmp_path, db_windows):
    from agent_py_agent.agent.user_space import kept_files

    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(4, 6, 0, 0))
    ensure_gateway_folders(paths)
    write_gateway_request(paths, _payload("ask-1", "owner-a"))
    write_gateway_request(paths, _payload("ask-2", "owner-b"))
    db_path = (
        kept_files.db_path_for_root(paths.root, "gateway")
        if kept_files.is_enabled(paths.root, scope="gateway")
        else paths.root / "requests" / "inbox-admission.sqlite3"
    )
    key = str(db_path)
    # 每次准入（含同一请求的幂等重入）各开一次 IMMEDIATE 写事务。
    assert db_windows.wait.snapshot()[key]["count"] >= 2


def test_pooled_write_checkout_records_the_physical_database(tmp_path, db_windows):
    path = tmp_path / "pooled.sqlite"

    def open_db():
        return sqlite3.connect(path, check_same_thread=False, cached_statements=0)

    pool = sqlite_pool.PooledSqlite(path, verify_open=open_db, ensure_schema=lambda _db: None)
    try:
        with pool.checkout(write=True) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS t (x)")
        with pool.checkout() as conn:
            conn.execute("SELECT 1").fetchone()
        with pool.checkout(write=True) as conn:
            conn.execute("INSERT INTO t VALUES (1)")
    finally:
        sqlite_pool.invalidate(path)
    assert db_windows.wait.snapshot()[str(pool.path)]["count"] == 2


def test_status_health_ranks_databases_by_window_p95_and_hides_paths(tmp_path, db_windows):
    paths = [str(tmp_path / f"db{index}.sqlite3") for index in range(10)]
    for index, path in enumerate(paths):
        db_windows.wait.observe(0.001 * (index + 1), path)
    db_windows.hold.observe(0.002, paths[9])
    db_windows.wait.observe(0.5, health_metrics.OVERFLOW_LABEL)
    published = status_health_module._sqlite_summary()["write_wait_by_db"]
    assert published["window_seconds"] == 60.0 and published["tracked"] == 11
    top = published["top"]
    expected = [health_metrics.OVERFLOW_LABEL] + [status_health_module._label(path) for path in paths[:2:-1]]
    assert list(top) == expected and len(top) == status_health_module.HEALTH_SQLITE_TOP_COUNT
    assert all(str(tmp_path) not in label for label in top)
    assert top[status_health_module._label(paths[9])]["hold"]["max_ms"] == 2.0
    assert top[status_health_module._label(paths[8])]["hold"] is None
    assert top[health_metrics.OVERFLOW_LABEL]["wait"]["max_ms"] == 500.0
