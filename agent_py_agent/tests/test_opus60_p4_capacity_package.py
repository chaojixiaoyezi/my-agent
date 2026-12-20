"""K01：真实候选在普通饱和时仍留两类预留，物理失败与退出能退票。"""

import os
import sqlite3
from collections import OrderedDict
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_scope import adopt_connection_scope
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    close_runtime_connection,
    guarded_runtime_connect,
)

_WAIT = 15


def _open(path, factory=sqlite3.Connection):
    return guarded_runtime_connect(path, lambda: sqlite3.connect(path, factory=factory))


def _lanes():
    return sqlite_pool.connection_budget_snapshot()["fds"]["sqlite_by_lane"]


@pytest.fixture
def isolated_sqlite_admission(monkeypatch):
    """本用例独占逻辑容量和闲置回收范围，真实进程 FD 仍照常计入。"""
    registry, capacity = sqlite_pool._Registry(), sqlite_pool._CapacityLedger()
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", registry)
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", capacity)
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
    monkeypatch.setattr(recovery_guard, "_PARKED", OrderedDict())
    # The secondary LRU holds records from the same parked-connection map.
    monkeypatch.setattr(recovery_guard, "_PARKED_LRU", OrderedDict())
    monkeypatch.setattr(recovery_guard, "_PARKED_BY_PATH", {})
    monkeypatch.setattr(recovery_guard, "_PARKED_PATH_COUNTS", {})
    with adopt_connection_scope(None):
        try:
            yield
        finally:
            registry.retire_idle(float("inf"))
            assert not registry.entries and not capacity.by_type


def test_sqlite_physical_budget_keeps_separate_renewal_and_control(monkeypatch, tmp_path):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_RESERVED_CONNECTIONS_PER_DB_COUNT", 1)
    path = tmp_path / "db.sqlite"
    before = _lanes()
    with ExitStack() as close:
        conn = _open(path)
        close.callback(close_runtime_connection, conn)
        conn.execute("create table evidence (value integer)")
        conn.commit()
        with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_connection_capacity"):
            _open(path)
        for lane in ("renewal", "control"):
            with sqlite_pool.sqlite_capacity_class(lane):
                reserved = _open(path)
                close.callback(close_runtime_connection, reserved)
                assert reserved.execute("select count(*) from evidence").fetchone() == (0,)
                with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_connection_capacity"):
                    _open(path)
        assert _lanes() == {lane: before[lane] + 1 for lane in before}
        assert conn.execute("select count(*) from evidence").fetchone() == (0,)
    assert _lanes() == before


def test_opening_reserves_before_factory_and_rolls_back_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    path = tmp_path / "db.sqlite"
    opened, release = Event(), Event()
    expected = RuntimeError("controlled init failure")
    failures = []

    def factory():
        opened.set()
        release.wait()
        raise expected

    def first():
        try:
            guarded_runtime_connect(path, factory)
        except BaseException as error:
            failures.append(error)

    worker = Thread(target=first)
    worker.start()
    try:
        assert opened.wait(_WAIT)
        fds = sqlite_pool.connection_budget_snapshot()["fds"]
        assert fds["pending_open_fds"] >= sqlite_pool.SQLITE_FDS_PER_CONNECTION_COUNT
        with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_connection_capacity"):
            guarded_runtime_connect(path, lambda: pytest.fail("capacity rejection must precede physical open"))
    finally:
        release.set()
        worker.join(_WAIT)
    assert not worker.is_alive() and failures == [expected]
    assert sqlite_pool.connection_budget_snapshot()["fds"]["pending_open_fds"] == 0
    close_runtime_connection(_open(path))


def test_failed_physical_close_retains_capacity_until_original_confirmation(monkeypatch, tmp_path):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    path = tmp_path / "db.sqlite"
    may_close = Event()

    class CloseBlocked(sqlite3.Connection):
        def close(self):
            if not may_close.is_set():
                raise sqlite3.OperationalError("controlled close failure")
            super().close()

    conn = _open(path, CloseBlocked)
    try:
        with pytest.raises(sqlite3.OperationalError, match="controlled close"):
            close_runtime_connection(conn)
        with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_connection_capacity"):
            _open(path)
        assert conn.execute("select 1").fetchone() == (1,)
    finally:
        may_close.set()
        close_runtime_connection(conn)
    close_runtime_connection(_open(path))


def test_real_pipe_pressure_preserves_both_fd_reserves(monkeypatch, tmp_path, isolated_sqlite_admission):
    resource = pytest.importorskip("resource")
    initial = sqlite_pool.connection_budget_snapshot()["fds"]
    if initial["total"] is None:
        pytest.skip("host has no actual FD enumeration")
    old_soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    low = initial["total"] + 28
    if hard != resource.RLIM_INFINITY and hard < low:
        pytest.skip("test process cannot set its own FD limit")
    monkeypatch.setattr(sqlite_pool, "SQLITE_FD_RESERVE_COUNT", 16)
    monkeypatch.setattr(sqlite_pool, "FD_SAMPLE_INTERVAL_SECONDS", 0)
    resource.setrlimit(resource.RLIMIT_NOFILE, (low, hard))
    try:
        with ExitStack() as close:
            for _ in range(7):
                for fd in os.pipe():
                    close.callback(os.close, fd)
            with pytest.raises(RuntimeDatabaseDeferred, match="fd_reserve_exhausted"):
                close.callback(close_runtime_connection, _open(tmp_path / "ordinary.sqlite"))
            for lane in ("renewal", "control"):
                with sqlite_pool.sqlite_capacity_class(lane):
                    conn = _open(tmp_path / f"{lane}.sqlite")
                    close.callback(close_runtime_connection, conn)
                    assert conn.execute("select 1").fetchone() == (1,)
            assert sqlite_pool.connection_budget_snapshot()["fds"]["total"] <= low
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (old_soft, hard))
    assert sqlite_pool.connection_budget_snapshot()["fds"]["total"] == initial["total"]


def test_real_postgres_reserves_across_engines_and_retires_only_idle(monkeypatch):
    target = os.environ.get("ASTRA_K01_REAL_POSTGRES")
    if not target:
        pytest.skip("explicit isolated PostgreSQL K01 endpoint is required")
    sqlalchemy = pytest.importorskip("sqlalchemy")

    from agent_py_agent.agent import storage_backend

    url = sqlalchemy.make_url(target)
    assert Path(url.query["host"]).is_dir() and url.query["port"] == "55491"
    monkeypatch.setattr(storage_backend, "POSTGRES_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(storage_backend, "POSTGRES_RESERVED_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOL_IDLE_TIMEOUT_SECONDS", 3600)
    pools = [storage_backend.StorageBackend(
        url.set(query={**url.query, "application_name": f"k01-{index}"}).render_as_string(hide_password=False),
    ) for index in range(3)]
    try:
        with ExitStack() as close:
            first = close.enter_context(pools[0].begin())
            pid = first.execute(sqlalchemy.text("select pg_backend_pid()")).scalar_one()
            with pytest.raises(RuntimeDatabaseDeferred, match="postgres_connection_capacity"):
                sqlalchemy.inspect(pools[1].engine).get_table_names()
            reservations = []
            for index, lane in enumerate(("renewal", "control"), 1):
                with sqlite_pool.sqlite_capacity_class(lane):
                    reserved = close.enter_context(pools[index].connect())
                    reservations.append(reserved.execute(sqlalchemy.text("select pg_backend_pid()")).scalar_one())
            assert len(set(reservations + [pid])) == 3
            [snapshot] = [row for row in sqlite_pool.connection_budget_snapshot()["pools"].values()
                          if row["backend"] == "postgres"]
            assert snapshot["in_use"] == 3 and snapshot["idle"] == 0 and len(snapshot["engines"]) == 3
            assert sqlite_pool.retire_idle_connections() == 0
            assert first.execute(sqlalchemy.text("select pg_backend_pid()")).scalar_one() == pid
        [snapshot] = [row for row in sqlite_pool.connection_budget_snapshot()["pools"].values()
                      if row["backend"] == "postgres"]
        assert snapshot["in_use"] == 0 and snapshot["idle"] == 1
        with pools[0].begin() as held:
            held_pid = held.execute(sqlalchemy.text("select pg_backend_pid()")).scalar_one()
            # 第二库/引擎的真正闲连接退场，不影响 held pool 账与业务事务。
            monkeypatch.setattr(storage_backend, "POSTGRES_CONNECTIONS_PER_DB_COUNT", 2)
            assert pools[1].scalar("select 1") == 1
            monkeypatch.setattr(sqlite_pool, "SQLITE_POOL_IDLE_TIMEOUT_SECONDS", 0)
            assert sqlite_pool.retire_idle_connections() == 1
            assert pools[0].engine.pool.checkedout() == 1
            assert held.execute(sqlalchemy.text("select pg_backend_pid()")).scalar_one() == held_pid
        assert sqlite_pool.retire_idle_connections() in (0, 1)
        assert pools[1].scalar("select 1") == 1
    finally:
        for backend in pools:
            backend.dispose()


def test_readonly_projection_shares_capacity_without_creating_sidecars(monkeypatch, tmp_path):
    from agent_py_agent.agent.io.readonly_sqlite import (
        ProjectionReadUnavailableError,
        readonly_sqlite_connection,
    )

    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    path = tmp_path / "existing.sqlite"
    ordinary = _open(path)
    try:
        ordinary.execute("create table evidence(value integer)")
        ordinary.execute("insert into evidence values (7)")
        ordinary.commit()
        names = sorted(p.name for p in tmp_path.iterdir())
        before = _lanes()
        with pytest.raises(ProjectionReadUnavailableError, match="sqlite_connection_capacity"):
            with readonly_sqlite_connection(path, blocking=False):
                pytest.fail("ordinary projection must not open beyond original capacity")
        for lane in ("renewal", "control"):
            with sqlite_pool.sqlite_capacity_class(lane):
                with readonly_sqlite_connection(path, blocking=False) as projection:
                    assert projection.execute("select value from evidence").fetchone() == (7,)
                    assert _lanes()[lane] == before[lane] + 1
        with pytest.raises(ProjectionReadUnavailableError, match="FileNotFoundError"):
            with readonly_sqlite_connection(tmp_path / "missing.sqlite"):
                pytest.fail("missing projection must not be created")
        assert sorted(p.name for p in tmp_path.iterdir()) == names
        assert _lanes() == before
    finally:
        close_runtime_connection(ordinary)


def test_history_projection_read_attaches_original_short_close_without_side_effects(monkeypatch, tmp_path):
    from agent_py_agent.agent.gateway_parts.request_context import _ledger_read_state

    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    path = tmp_path / "original-ledger.sqlite"
    first = _open(path)
    try:
        first.execute("create table repairs(thread text)")
        first.execute("create table coverage(thread text, identity text, cursor integer, stamp text)")
        first.execute("insert into repairs values ('original')")
        first.execute("insert into coverage values ('original', 'inode', 4, 'stamp')")
        first.commit()
        names = sorted(p.name for p in tmp_path.iterdir())
        before = _lanes()
        with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_connection_capacity"):
            _ledger_read_state(path, "original")
        with sqlite_pool.sqlite_capacity_class("control"):
            assert _ledger_read_state(path, "original") == (True, ("inode", 4, "stamp"))
        assert _lanes() == before
        assert sorted(p.name for p in tmp_path.iterdir()) == names
    finally:
        close_runtime_connection(first)


def test_postgres_one_engine_gate_and_autonomous_idle_return(monkeypatch):
    target = os.environ.get("ASTRA_K01_REAL_POSTGRES")
    if not target:
        pytest.skip("explicit isolated PostgreSQL K01 endpoint is required")
    pytest.importorskip("sqlalchemy")
    from agent_py_agent.agent import storage_backend

    monkeypatch.setattr(storage_backend, "POSTGRES_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(storage_backend, "POSTGRES_RESERVED_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOL_IDLE_TIMEOUT_SECONDS", 0.1)
    pool = storage_backend.StorageBackend(target, pool_size=1, max_overflow=0)
    try:
        with ExitStack() as close:
            first = close.enter_context(pool.begin())
            from sqlalchemy import text

            pid = first.execute(text("select pg_backend_pid()")).scalar_one()
            for lane in ("renewal", "control"):
                with sqlite_pool.sqlite_capacity_class(lane):
                    reserved = close.enter_context(pool.connect())
                    assert reserved.execute(text("select pg_backend_pid()")).scalar_one() != pid
            with pytest.raises(RuntimeDatabaseDeferred, match="postgres_pool_capacity"):
                pool.scalar("select 1")
            assert first.execute(text("select pg_backend_pid()")).scalar_one() == pid
        deadline = monotonic() + _WAIT
        while True:
            [row] = [item for item in sqlite_pool.connection_budget_snapshot()["pools"].values()
                     if item["backend"] == "postgres"]
            if row["in_use"] == 0 and row["idle"] == 0:
                break
            assert monotonic() < deadline
            sleep(0.05)
    finally:
        pool.dispose()


def test_default_sqlite_pool_handles_128_callers_without_unbounded_opens(tmp_path, isolated_sqlite_admission):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock

    path = tmp_path / "concurrent.sqlite"
    start = Event()
    metrics = []
    observations = Lock()

    def open_db():
        return sqlite3.connect(path, check_same_thread=False, cached_statements=0)

    pool = sqlite_pool.PooledSqlite(path, verify_open=open_db, ensure_schema=lambda _db: None)
    baseline = sqlite_pool.connection_budget_snapshot()["fds"]["sqlite_by_lane"]["ordinary"]

    def check(index):
        start.wait()
        with pool.checkout() as conn:
            assert conn.execute("select ?", (index,)).fetchone() == (index,)
            state = sqlite_pool._CAPACITY.snapshot()
            with observations:
                metrics.append((state["sqlite_by_lane"]["ordinary"] - baseline,
                                state["sqlite_cached_by_db"].get(str(path), 0)))
        return index

    with ThreadPoolExecutor(max_workers=128) as workers:
        submitted = [workers.submit(check, i) for i in range(128)]
        start.set()
        assert [future.result(_WAIT) for future in submitted] == list(range(128))
    peak, cached = zip(*metrics)
    assert 1 <= max(peak) <= sqlite_pool.SQLITE_CONNECTIONS_PER_DB_COUNT
    assert 1 <= max(cached) <= sqlite_pool.SQLITE_CACHE_PER_DB_COUNT
    sqlite_pool.invalidate(path)
    assert sqlite_pool.connection_budget_snapshot()["fds"]["sqlite_by_lane"]["ordinary"] == baseline


def test_postgres_retirement_keeps_an_active_record_in_same_pool(monkeypatch):
    target = os.environ.get("ASTRA_K01_REAL_POSTGRES")
    if not target:
        pytest.skip("explicit isolated PostgreSQL K01 endpoint is required")
    sqlalchemy = pytest.importorskip("sqlalchemy")

    from agent_py_agent.agent.storage_backend import StorageBackend

    monkeypatch.setattr(sqlite_pool, "SQLITE_POOL_IDLE_TIMEOUT_SECONDS", 3600)
    pool = StorageBackend(target, pool_size=2, max_overflow=0)
    original_pool = pool.engine.pool
    try:
        with pool.begin() as active:
            active_pid = active.execute(sqlalchemy.text("select pg_backend_pid()")).scalar_one()
            idle_pid = pool.scalar("select pg_backend_pid()")
            assert idle_pid != active_pid
            assert original_pool.checkedout() == original_pool.checkedin() == 1
            monkeypatch.setattr(sqlite_pool, "SQLITE_POOL_IDLE_TIMEOUT_SECONDS", 0)
            assert sqlite_pool.retire_idle_connections() == 1
            assert pool.engine.pool is original_pool
            assert original_pool.checkedout() == 1 and original_pool.checkedin() == 0
            assert active.execute(sqlalchemy.text("select pg_backend_pid()")).scalar_one() == active_pid
    finally:
        pool.dispose()
