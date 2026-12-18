"""SQLite 借用、后台退役与容量压力的跨 owner 竞争回归。"""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    retire_parked_runtime_connections,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.tests.support.sqlite_cache import sqlite_cache_state
from agent_py_agent.tests.test_r4_native_retirement_slice import (
    _parked,
)
from agent_py_agent.tests.test_r4_native_retirement_slice import (
    isolate_retirement_state as isolate_retirement_state,
)


@pytest.fixture
def registry(isolate_retirement_state):
    registry = sqlite_pool._REGISTRY
    registry.next_retirement = float("inf")
    yield registry
    if registry.retirement_future is not None:
        registry.retirement_future.exception(timeout=5)


@pytest.fixture(params=["local-main", "feishu-scoped-owner"])
def owner_pair(request, tmp_path):
    local = resolve_owner_home_location(tmp_path, OwnerIdentity.local_main()).owner_home_dir
    feishu = resolve_owner_home_location(tmp_path, OwnerIdentity.provider_user("feishu", "ou_wave_m")).owner_home_dir
    if request.param == "local-main":
        return local, feishu
    return feishu, local


def _database(owner, name):
    path = owner / "data" / "retirement-checkout" / f"{name}.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        with closing(db.execute("PRAGMA journal_mode=WAL")) as cursor:
            assert cursor.fetchone() == ("wal",)
        db.execute("CREATE TABLE facts (value INTEGER PRIMARY KEY)").close()
        db.execute(
            "WITH RECURSIVE rows(value) AS (VALUES(1) UNION ALL SELECT value + 1 FROM rows WHERE value < 1024) "
            "INSERT INTO facts SELECT value FROM rows"
        ).close()
    return path


def _pool(path):
    return sqlite_pool.PooledSqlite(
        path,
        verify_open=lambda: sqlite3.connect(path, check_same_thread=False, cached_statements=0),
        ensure_schema=lambda _db: None,
    )


def _borrow(pool):
    with pool.checkout() as db, closing(db.execute("SELECT count(*), max(value) FROM facts")) as cursor:
        return cursor.fetchone()


def _cached_writer(registry, path, prepare_close, *, expired):
    info = path.stat()
    with sqlite_pool.checkout_budgeted_writer(
        path,
        (info.st_dev, info.st_ino),
        open_connection=lambda: sqlite_pool.open_budgeted_sqlite(path, check_same_thread=False, cached_statements=0),
        prepare_close=prepare_close,
    ) as db, db:
        db.execute("INSERT INTO facts VALUES (1025)").close()
    [entry] = registry.entries[path]
    if expired:
        entry.idle_since = sqlite_pool._now() - sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS - 1
    return entry


def test_due_checkout_queries_while_unrelated_physical_close_waits(owner_pair, registry):
    target_owner, retiring_owner = owner_pair
    target = _pool(_database(target_owner, "request"))
    entered, release = threading.Event(), threading.Event()
    close_threads = []

    def block_close(_connection):
        close_threads.append(threading.current_thread().name)
        entered.set()
        assert release.wait(10)

    first = _cached_writer(registry, _database(retiring_owner, "first"), block_close, expired=True)
    second = _cached_writer(registry, _database(retiring_owner, "second"), None, expired=True)
    registry.next_retirement = float("-inf")
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite-checkout-caller") as executor:
        requested = executor.submit(_borrow, target)
        try:
            assert entered.wait(5)
            assert requested.result(timeout=5) == (1024, 1024)
            assert close_threads == ["storage-idle-retirement"]
            retirement = registry.retirement_future
            assert retirement is not None and not retirement.done()
            assert not sqlite_pool.physical_sqlite_close_confirmed(first.conn)
            assert not sqlite_pool.physical_sqlite_close_confirmed(second.conn)
            row = sqlite_pool.sqlite_health_snapshot()["by_db"][str(first.state.path)]
            assert (row["reserved"], row["closing"]) == (1, 1)
        finally:
            release.set()
    assert retirement.result(timeout=5) >= 1
    assert sqlite_pool.physical_sqlite_close_confirmed(first.conn)


def test_failed_unrelated_close_preserves_ticket_and_reports_through_maintenance(owner_pair, registry, caplog):
    _assert_failed_close_recovery(owner_pair, registry, caplog, occupied_phase=None)


@pytest.mark.parametrize("occupied_phase", ["first", "retry"])
def test_failed_close_retries_after_an_occupied_slice(owner_pair, registry, caplog, occupied_phase):
    _assert_failed_close_recovery(owner_pair, registry, caplog, occupied_phase=occupied_phase)


def _assert_failed_close_recovery(owner_pair, registry, caplog, *, occupied_phase):
    target_owner, retiring_owner = owner_pair
    target = _pool(_database(target_owner, "request"))
    retiring = _database(retiring_owner, "writer")
    failure = OSError("controlled WAL review write failure")
    attempts = []

    def fail_once(connection):
        attempts.append(connection)
        if len(attempts) == 1:
            raise failure

    entry = _cached_writer(registry, retiring, fail_once, expired=True)

    def due_checkout(previous):
        registry.next_retirement = float("-inf")
        assert _borrow(target) == (1024, 1024)
        current = registry.retirement_future
        assert current is not None and current is not previous
        return current

    initial_generation = entry.generation

    def assert_entry_retained(failed_once):
        assert attempts == ([entry.conn] if failed_once else [])
        assert entry in registry.entries[retiring]
        assert entry.generation == (-1 if failed_once else initial_generation)
        assert not sqlite_pool.physical_sqlite_close_confirmed(entry.conn)
        assert sqlite_pool.sqlite_health_snapshot()["by_db"][str(retiring)]["reserved"] == 1

    # 9e2fba8f4 把首个借用片当作必有结果；竞争或到期可让出空片，但票据必须保留，后续必须真正关闭。
    def finish_due_slices(future, deadline, *, failed_once):
        for visit in range(16):
            closed = future.result(timeout=max(0, deadline - time.monotonic()))
            if closed != 0:
                return closed
            assert_entry_retained(failed_once)
            if visit == 15 or time.monotonic() >= deadline:
                pytest.fail("SQLite close never progressed across due checkouts")
            future = due_checkout(future)

    with registry.retirement_slice_lock if occupied_phase == "first" else nullcontext():
        first = due_checkout(None)
        deadline = time.monotonic() + 5
        if occupied_phase == "first":
            assert first.result(timeout=5) == 0
    with pytest.raises(OSError) as initial:
        finish_due_slices(first, deadline, failed_once=False)
    assert initial.value is failure
    failed = registry.retirement_future
    assert_entry_retained(True)
    assert any(
        record.threadName == "storage-idle-retirement"
        and str(retiring) in record.getMessage()
        and record.exc_info is not None
        and record.exc_info[1] is failure
        for record in caplog.records
    )

    with registry.retirement_slice_lock if occupied_phase == "retry" else nullcontext():
        retry = due_checkout(failed)
        with pytest.raises(OSError, match="controlled WAL review write failure") as reported:
            sqlite_pool.schedule_idle_retirement(max_entries=16, max_ms=500)
        assert reported.value is failure and registry.retirement_future is retry
        deadline = time.monotonic() + 5
        if occupied_phase == "retry":
            assert retry.result(timeout=5) == 0

    assert finish_due_slices(retry, deadline, failed_once=True) == 1
    assert attempts == [entry.conn, entry.conn]
    assert sqlite_pool.physical_sqlite_close_confirmed(entry.conn)
    assert str(retiring) not in sqlite_pool.sqlite_health_snapshot()["by_db"]
    with closing(sqlite3.connect(retiring)) as db, closing(db.execute("SELECT max(value) FROM facts")) as cursor:
        assert cursor.fetchone() == (1025,)


@pytest.fixture(scope="module")
def earlier_parked_connection(tmp_path_factory):
    # 模拟同一 CI 批次前一份文件已停放的连接，先于函数级独立账本创建。
    path = tmp_path_factory.mktemp("previous") / "parked.db"
    with sqlite_cache_state():
        connection = _parked(path)
        try:
            yield connection
        finally:
            retire_parked_runtime_connections(path)
            assert sqlite_pool.physical_sqlite_close_confirmed(connection)


@pytest.mark.parametrize("close_fails", [False, True])
def test_true_capacity_pressure_attempts_only_one_physical_close(
    owner_pair, registry, monkeypatch, close_fails, earlier_parked_connection,
):
    target_owner, retiring_owner = owner_pair
    target = _pool(_database(target_owner, "request"))
    retiring = _database(retiring_owner, "capacity")
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_PROCESS_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", 0.1)
    attempts = []

    def close(connection):
        attempts.append(connection)
        if close_fails and len(attempts) == 1:
            raise OSError("controlled unrelated close refusal")

    entry = _cached_writer(registry, retiring, close, expired=False)
    if close_fails:
        with pytest.raises(RuntimeDatabaseDeferred) as refused:
            _borrow(target)
        assert refused.value.reason == "sqlite_connection_capacity_process"
        assert refused.value.effect_outcome == "not_started"
        assert attempts == [entry.conn]
        assert entry in registry.entries[retiring]
        assert not sqlite_pool.physical_sqlite_close_confirmed(entry.conn)
        assert sqlite_pool.schedule_idle_retirement(max_entries=16, max_ms=500)
        assert registry.retirement_future.result(timeout=5) == 1
        assert _borrow(target) == (1024, 1024)
        assert attempts == [entry.conn, entry.conn]
    else:
        assert _borrow(target) == (1024, 1024)
        assert attempts == [entry.conn]
        assert registry.retirement_future is None
    assert sqlite_pool.physical_sqlite_close_confirmed(entry.conn)
    assert not sqlite_pool.physical_sqlite_close_confirmed(earlier_parked_connection)
