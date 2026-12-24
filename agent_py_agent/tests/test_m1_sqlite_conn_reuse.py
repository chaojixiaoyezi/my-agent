"""调度车道共享物理连接，不共享事务、游标、模式或执行身份。"""
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.runtime import BackgroundMainAgentScheduler
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.io.sqlite_connection import TrackedSQLiteConnection
from agent_py_agent.agent.scheduler.due_index import SchedulerClaimClock, SchedulerDueIndex
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)

pytestmark = pytest.mark.usefixtures("isolated_sqlite_cache")


def _observe(monkeypatch):
    native = sqlite3.connect
    opened = []

    def record(*args, **kwargs):
        db = native(*args, **kwargs)
        opened.append((str(args[0]), db))
        return db

    monkeypatch.setattr(sqlite3, "connect", record)
    return opened


def _scheduler(root):
    scheduler = object.__new__(BackgroundMainAgentScheduler)
    scheduler.scheduler_service = SimpleNamespace(repository=SimpleNamespace(root=root))
    return scheduler


def _lane(root, *steps):
    scheduler = _scheduler(root)
    pending = list(steps)
    scheduler.scheduler_service.tick_slice_continuable = lambda: bool(pending)

    def advance(**kwargs):
        pending.pop(0)()
        return []

    scheduler._scheduler_tick_slice = advance
    scheduler.advance_scheduler_runs(deadline=time.monotonic() + 20)
    assert not pending


def _write(clock, source="first", timeout=5.0):
    with clock.write_scope(timeout=timeout) as db:
        db.execute("INSERT OR REPLACE INTO claim_clock_state VALUES(1,?,10)", (source,))
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == int(timeout * 1000)
        return db


@pytest.mark.parametrize("owner", ["providers/feishu/users/ou_slice", "local/main"])
def test_lane_reuses_clock_modes_and_projection_between_slices(tmp_path, monkeypatch, owner):
    root = tmp_path / owner / "data/scheduler"
    root.mkdir(parents=True)
    clock = SchedulerClaimClock(root / "claim_clock.sqlite3")
    index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    spec = dict(provider="local", kind="main", id="main") if owner == "local/main" else dict(
        provider="feishu", kind="user", id="ou_slice")
    opened = _observe(monkeypatch)
    stale = []

    def step(n):
        if stale:
            with pytest.raises(sqlite3.ProgrammingError):
                stale[-1].execute("SELECT 1")
        stale.append(_write(clock, str(n), timeout=0 if n == 1 else 5))
        assert clock.apply_renewals({"runs": {"r": {}}}) == {"runs": {"r": {}}}
        assert index.publish_due(spec, 100 + n, now=n, deadline=time.monotonic() + 2) == 100 + n
        assert not any(sqlite3.Connection.in_transaction.__get__(db)
                       for _, db in opened if not sqlite_pool.physical_sqlite_close_confirmed(db))

    _lane(root, lambda: step(1), lambda: step(2), lambda: step(3))
    assert sum(name.endswith("?mode=ro") for name, _ in opened) == 1
    assert sum(name.endswith("?mode=rw") for name, _ in opened) == 1
    assert sum(name == str(index.path) for name, _ in opened) == 1
    assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for _, db in opened)
    assert index.next_due_at(spec) == 103


@pytest.mark.parametrize("entry", ["inline", "worker"])
def test_inline_and_tick_thread_both_own_their_scope(tmp_path, monkeypatch, entry):
    clock = SchedulerClaimClock(tmp_path / "clock.db")
    opened = _observe(monkeypatch)

    def repeat(*args, **kwargs):
        _write(clock)
        _write(clock)
        return []

    scheduler = _scheduler(tmp_path)
    if entry == "inline":
        scheduler.scheduler_service._verify_service_idle_state = lambda *_a, **_k: False
        scheduler.scheduler_service._record_service_idle_state = lambda *_a, **_k: None
        scheduler.scheduler_service._tick_progress = SimpleNamespace(
            run=repeat,
            _try_idle_fast_path=lambda *_a, **_k: False,
            pending=lambda: False,
        )
        SchedulerService.prepare_tick_slice(scheduler.scheduler_service, now=1, deadline=time.monotonic() + 10, limit=1)
    else:
        scheduler._consume_ready_sources = repeat
        scheduler.tick_thread("synthetic")
    assert len(opened) == 1 and sqlite_pool.physical_sqlite_close_confirmed(opened[0][1])


def test_non_lane_and_reserved_class_use_short_connections(tmp_path, monkeypatch):
    clock = SchedulerClaimClock(tmp_path / "clock.db")
    opened = _observe(monkeypatch)
    with sqlite_scope.sqlite_connection_scope(True):
        _write(clock)
        _write(clock)
    with sqlite_pool.sqlite_capacity_class("renewal"):
        _lane(tmp_path, lambda: _write(clock), lambda: _write(clock))
    assert len(opened) == 4 and all(sqlite_pool.physical_sqlite_close_confirmed(db) for _, db in opened)


def test_rollback_nested_read_deadline_and_cursor_expiry(tmp_path):
    clock = SchedulerClaimClock(tmp_path / "clock.db")

    def step():
        _write(clock)
        with pytest.raises(ValueError, match="cancel"):
            with clock.write_scope() as writer:
                cursor = writer.execute("SELECT source FROM claim_clock_state")
                writer.execute("UPDATE claim_clock_state SET source='dirty'")
                with clock._connection() as reader:
                    assert clock.current_source(reader) == "first"
                raise ValueError("cancel")
        with pytest.raises(sqlite3.ProgrammingError):
            cursor.fetchone()
        with clock._connection(timeout=0) as reader:
            assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 0
            reader.execute("BEGIN")
            assert clock.current_source(reader) == "first"
        with clock._connection() as reader:
            assert not reader.in_transaction
            assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        with pytest.raises(BlockingIOError):
            with clock._connection(deadline=time.monotonic() - 1):
                pytest.fail("expired")
    _lane(tmp_path, step)


def test_renewals_do_not_cache_the_result_or_keep_read_transactions(tmp_path):
    clock = SchedulerClaimClock(tmp_path / "clock.db")
    claim = "claim_1_abc"
    runs = {"r": dict(status="running", claim_id=claim, claim_epoch=1)}

    def step():
        with clock.write_scope() as db:
            db.execute("INSERT INTO claim_clock VALUES ('r',?,10,5,1)", (claim,))
        assert clock.apply_renewals({"runs": runs})["runs"]["r"]["claim_expires_at"] == 10
        with clock.write_scope(timeout=0) as db:
            db.execute("UPDATE claim_clock SET expires_at=99")
        assert clock.apply_selected_renewals(runs, {"r": claim}, deadline=time.monotonic() + 10)["r"]["claim_expires_at"] == 99
        assert clock.round_check_page("old", 1, time.monotonic() + 10, now=1) is None
        _write(clock, "next", timeout=0)
    _lane(tmp_path, step)


def test_foreign_execution_and_other_owner_do_not_borrow_lane(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    clock = SchedulerClaimClock(tmp_path / "clock.db")
    second = SchedulerClaimClock(other / "clock.db")
    opened = _observe(monkeypatch)

    def step():
        _write(clock)
        ctx = copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(ctx.run, _write, clock).result()
        _lane(other, lambda: _write(second), lambda: _write(second))
        _write(clock)
    _lane(tmp_path, step)
    assert len(opened) == 3
    assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for _, db in opened)


def test_generation_change_never_reuses_old_clock(tmp_path, monkeypatch):
    clock = SchedulerClaimClock(tmp_path / "clock.db")
    other = SchedulerClaimClock(tmp_path / "other.db")
    _write(other, "new")
    opened = _observe(monkeypatch)

    def step():
        _write(clock, "old")
        other.path.replace(clock.path)
        with clock.write_scope() as writer:
            assert clock.current_source(writer) == "new"
    _lane(tmp_path, step)
    assert len(opened) == 2


def _pool(path):
    return sqlite_pool.PooledSqlite(
        path, ensure_schema=lambda db: db.execute("CREATE TABLE IF NOT EXISTS proof(v)"),
        verify_open=lambda: sqlite3.connect(path, check_same_thread=False, cached_statements=0, factory=TrackedSQLiteConnection),
    )


def _use(pool):
    with pool.checkout() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1


@pytest.fixture
def retire_one(monkeypatch, isolated_sqlite_cache):
    # 捕获原清退工位的工作项：在本文显式调度前不得同步关闭其它 owner 的 WAL。
    calls = []
    sqlite_pool._REGISTRY.next_retirement = float("inf")
    clock = SimpleNamespace(start=lambda call, delay: calls.append(call))
    monkeypatch.setattr(sqlite_pool, "_storage_retirement_clock_locked", lambda: clock)

    def run():
        assert len(calls) == 1
        call = calls.pop()
        call.context.run(call.fn)
    return run


def test_process_pressure_evicts_lru_owner_not_first_file(tmp_path, monkeypatch, retire_one):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CACHE_PER_PROCESS_COUNT", 2)
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits(cache_per_process=3))
    a, b, c = (tmp_path / owner for owner in ("a", "b", "c"))
    for root in (a, b, c):
        root.mkdir()
    a1, a2, b1 = _pool(a / "1.db"), _pool(a / "2.db"), _pool(b / "1.db")
    _lane(a, lambda: _use(a1), lambda: _use(a2))
    _lane(b, lambda: _use(b1))
    _lane(a, lambda: _use(a2))  # 最旧的文件是 a1，但最久没工作的 owner 是 b。
    assert sqlite_pool._CAPACITY.cache_total == 3

    def check():
        with sqlite_scope.sqlite_owner_lane(c):
            _write(SchedulerClaimClock(c / "clock.db"))
        assert set(sqlite_pool._CAPACITY.cached) == {a1.path, a2.path, b1.path}
        retire_one()
        _write(SchedulerClaimClock(c / "clock.db"))
        assert sqlite_pool._CAPACITY.cache_total == 3
        assert set(sqlite_pool._CAPACITY.cached) == {a1.path, a2.path, c / "clock.db"}
    _lane(c, check)
    assert sqlite_pool._CAPACITY.cache_total == 2


def test_active_owner_share_uses_current_profile_and_expires(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CACHE_PER_PROCESS_COUNT", 3)
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits(cache_per_process=4))
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()

    def step():
        with sqlite_scope.sqlite_owner_lane(b):
            for i in range(3):
                _write(SchedulerClaimClock(b / f"{i}.db"))
            assert sqlite_pool._CAPACITY.cache_total == 2
        assert sqlite_pool._CAPACITY.cache_total == 0
        for i in range(3):
            _write(SchedulerClaimClock(a / f"{i}.db"))
        assert sqlite_pool._CAPACITY.cache_total == 3
    _lane(a, step)
    assert sqlite_pool._CAPACITY.cache_total == 0


def test_full_cache_defers_zero_timeout_reclaim_until_slice_boundary(tmp_path, monkeypatch, retire_one):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CACHE_PER_PROCESS_COUNT", 1)
    cold, hot = tmp_path / "cold", tmp_path / "hot"
    cold.mkdir()
    hot.mkdir()
    pool = _pool(cold / "other.db")
    _lane(cold, lambda: _use(pool))
    clock = SchedulerClaimClock(hot / "clock.db")
    opened = _observe(monkeypatch)

    def step():
        with sqlite_scope.sqlite_owner_lane(hot):
            _write(clock, timeout=0)
            assert set(sqlite_pool._CAPACITY.cached) == {pool.path}  # 热事务里不关闭另一 owner 的 WAL。
        assert set(sqlite_pool._CAPACITY.cached) == {pool.path}
        retire_one()
        assert not sqlite_pool._CAPACITY.cache_total
        _write(clock, timeout=0)
        _write(clock, timeout=0)
    _lane(hot, step)
    assert len(opened) == 2
    assert not sqlite_pool._REGISTRY.active_owners and not sqlite_pool._REGISTRY.owner_lru


def test_lru_cannot_take_an_active_owner_or_an_entry_reborrowed_during_selection(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    pa, pb = _pool(a / "x.db"), _pool(b / "x.db")
    _lane(a, lambda: _use(pa))
    _lane(b, lambda: _use(pb))
    registry = sqlite_pool._REGISTRY
    with sqlite_scope.sqlite_owner_lane(a):
        assert registry.reclaim_oldest_idle(by_owner=True)
        assert not registry.reclaim_oldest_idle(by_owner=True)
        assert set(sqlite_pool._CAPACITY.cached) == {pa.path}
    from agent_py_agent.agent.runtime_db import recovery_guard

    def borrow_again(*, before):
        _lane(a, lambda: _use(pa))
        return False
    monkeypatch.setattr(recovery_guard, "evict_parked_runtime_connection", borrow_again)
    assert not registry.reclaim_oldest_idle(by_owner=True)
    assert set(sqlite_pool._CAPACITY.cached) == {pa.path}


def test_due_writer_does_not_keep_a_transaction_across_publish_or_busy_timeout(tmp_path):
    index = SchedulerDueIndex(tmp_path / "due.db")
    owner = {"provider": "feishu", "kind": "user", "id": "synthetic"}

    def step():
        index.publish_due(owner, 20, now=1)
        with index._projection_writer(deadline=time.monotonic() + 0.25) as writer:
            assert 0 <= writer.execute("PRAGMA busy_timeout").fetchone()[0] <= 250
            assert not writer.in_transaction
        with index._projection_writer() as writer:
            assert writer.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        assert index.publish_later_due(owner, 30, confirmed_at=2, deadline=time.monotonic() + 2)
        assert index.owner_due_projection(owner, deadline=time.monotonic() + 2) == (30, 2)
    _lane(tmp_path, step)


def test_statement_error_or_scope_exit_drops_lifetime_state(tmp_path, monkeypatch):
    clock = SchedulerClaimClock(tmp_path / "clock.db")
    opened = _observe(monkeypatch)

    def step():
        with clock.write_scope() as writer:
            with pytest.raises(sqlite3.OperationalError):
                writer.execute("SELECT * FROM nonexistent")
        _write(clock)
        assert len(opened) == 2
        raise ValueError("stop")
    with pytest.raises(ValueError, match="stop"):
        _lane(tmp_path, step)
    assert not sqlite_pool._REGISTRY.active_owners
    assert all(sqlite_pool.physical_sqlite_close_confirmed(db) for _, db in opened)
