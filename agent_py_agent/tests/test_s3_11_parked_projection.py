"""S3-11a：受守护投影连接跨线程停放复用（recovery_guard 的归属交接）。

背景（S3 macOS 门，链末树，60 会话 × 30 min）：每分钟 connect 为基线的 0.706，探针+池 fstat 13.2k/s。connect 的长尾很平，
同线程 100 ms 内重连只占 23.5%；探针全扫只能靠"少开新的物理投影连接"来降。投影连接登记在 recovery_guard 的线程私有表里，
作用域也是线程私有的：归还后要么丢弃，要么留在原线程直到作用域结束，别的线程只能新开、再探一次库头。

锁定：
- 线程 A 归还后线程 B 复用同一条物理连接：只 connect 一次（有无作用域都如此）；停放借出前再核一次库头（T8-01：
  原位覆写不换 inode，停放连接的页缓存与 WAL 会掩盖坏库头）。
- 归还复位：未结束事务回滚、本次游标关闭、行/文本工厂与授权、跟踪回调复位，脏状态不会带给下一个借用者；旧租期失效。
- 复位失败（借用期间记过语句错误）即物理关闭退役，额度在物理关闭之后才归还。
- 换库（库文件换 inode、代次锁侧车换 inode、停放代次变化）使停放连接失效，回到新开路径（重新探库头）。
- 恢复仍够得着停放连接：EX 代次门入口会关掉它们，EX 随即拿到；待恢复意图让下一次借用或定期退役关掉它们。
- 每库与全进程停放上限；受压时最先回收停放连接；停放连接计入 /status 的闲置与账本缓存；到期由定期退役清理。
- 平台：模拟无 dir_fd 时照样复用。fork 子进程不借出、也不关闭继承的停放连接。
- 并发借出互斥：同一物理连接同一时刻只在一个线程手里。
- 心跳取消检查（S3-11a-cw）：两次 runtime.db 读共用一条连接。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_pool, sqlite_probe, sqlite_scope
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.tests.support.sqlite_lease_assertions import (
    sqlite_cache_room as sqlite_cache_room,
)

TAG = "s3-11-test"


@pytest.fixture(autouse=True)
def _drain_parked():
    yield
    parked = getattr(recovery_guard, "_PARKED", {})
    for path in {key[0] for key in tuple(parked)}:
        recovery_guard.retire_parked_runtime_connections(path)


def _seed(path, rows=0):
    with sqlite3.connect(path) as seed:
        seed.execute("PRAGMA journal_mode=WAL")
        seed.execute("CREATE TABLE IF NOT EXISTS proof(value INTEGER)")
        seed.executemany("INSERT INTO proof VALUES (?)", [(value,) for value in range(rows)])
    seed.close()


class _Counter:
    def __init__(self, monkeypatch):
        self.connects, self.probes = [], []
        real_connect, real_probe = sqlite3.connect, sqlite_probe._opened_sqlite_header

        def connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            self.connects.append(conn)
            return conn

        def probe(*args, **kwargs):
            self.probes.append(args[0])
            return real_probe(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", connect)
        monkeypatch.setattr(sqlite_probe, "_opened_sqlite_header", probe)


def _opener(path, read_only=False, timeout=0):
    return lambda: sqlite_scope.connect_projection_sqlite(path, read_only=read_only, timeout=timeout)


def _use(path, body=None, *, read_only=False, tag=TAG, timeout=0):
    with sqlite_scope.scoped_connection(path, read_only, _opener(path, read_only, timeout=timeout), shared=tag) as conn:
        if body is None:
            return conn.execute("SELECT count(*) FROM proof").fetchone()[0]
        return body(conn)


def _in_thread(function):
    result, errors = [], []

    def run():
        try:
            result.append(function())
        except BaseException as error:  # noqa: BLE001 交回主线程断言
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(60)
    assert not thread.is_alive()
    if errors:
        raise errors[0]
    return result[0]


def _parked(path):
    target = Path(os.path.abspath(path))
    with recovery_guard._PARKED_LOCK:
        return [record for key, stack in recovery_guard._PARKED.items() if key[0] == target for record in stack]


def _raw(lease):
    return object.__getattribute__(lease, "_target")


def _held(path):
    return sqlite_pool._CAPACITY.by_db.get(("sqlite", Path(os.path.abspath(path)), "ordinary"), 0)



# (EX) 本线程持该库 EX（不建恢复意图，如运行库操作索引维护）期间打开的连接，代次门借的是 EX 描述符的副本：
#   归还时不停放，EX 作用域退出后别的打开照常拿到 SH；停放了副本时 EX 会一直留着，SH 打开报 generation_busy。
@pytest.mark.usefixtures("sqlite_cache_room")
def test_a_connection_opened_inside_an_exclusive_scope_is_never_parked(tmp_path):
    path = tmp_path / "projection.sqlite3"
    _seed(path)
    with recovery_guard.runtime_db_generation_guard(path, exclusive=True, create_intent=False):
        assert _use(path) == 0
        assert _parked(path) == []
    with recovery_guard.runtime_db_generation_guard(path):
        pass
    assert _use(path) == 0
    assert len(_parked(path)) == 1, "EX 之外打开的连接照常停放"

# (1) 线程 A 归还后线程 B 复用同一条物理连接：一次 connect；新开与停放借出各探一次库头（T8-01）；有无作用域都如此。
@pytest.mark.parametrize("scoped", [False, True], ids=["no-scope", "owned-scope"])
def test_a_connection_returned_by_one_thread_is_reused_by_another(tmp_path, monkeypatch, scoped):
    path = tmp_path / "projection.sqlite3"
    _seed(path)
    counter = _Counter(monkeypatch)

    def use():
        with sqlite_scope.sqlite_connection_scope(True) if scoped else nullcontext():
            return _use(path, lambda conn: (id(_raw(conn)), conn.execute("SELECT count(*) FROM proof").fetchone()[0]))

    first, second = _in_thread(use), _in_thread(use)
    assert first == second
    assert len(counter.connects) == 1
    assert len(counter.probes) == 2, "新开一次 + 停放借出前再核一次（T8-01）"
    assert len(_parked(path)) == 1


# (2) 归还复位：事务回滚、游标关闭、行/文本工厂、授权与跟踪回调复位；下一个借用者看不到任何脏状态。
def test_parking_scrubs_transaction_cursors_factories_and_callbacks(tmp_path):
    path = tmp_path / "projection.sqlite3"
    _seed(path, rows=50)
    traced = []

    def dirty(conn):
        raw = _raw(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO proof VALUES (999)")
        conn.execute("SELECT value FROM proof").fetchone()  # 留一条半读游标
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(traced.append)
        raw.set_authorizer(lambda *args: sqlite3.SQLITE_DENY)  # 绕过租期直接装在物理连接上
        raw.text_factory = bytes
        return raw

    raw = _in_thread(lambda: _use(path, dirty))
    [record] = _parked(path)
    assert record["conn"] is raw
    assert not raw.in_transaction
    assert raw.row_factory is None and raw.text_factory is str
    assert len(raw._lease_cursors) == 0
    traced.clear()

    def clean(conn):
        assert _raw(conn) is raw
        assert not conn.in_transaction
        return conn.execute("SELECT value FROM proof ORDER BY value DESC LIMIT 1").fetchall(), conn.row_factory

    rows, factory = _in_thread(lambda: _use(path, clean))
    assert rows == [(49,)]
    assert factory is None
    assert traced == []


# (2b) 归还后旧租期立即失效：留着的引用碰不到已经停放（可能已交给别的线程）的物理连接。
def test_a_stale_lease_cannot_touch_the_parked_connection(tmp_path):
    path = tmp_path / "projection.sqlite3"
    _seed(path)
    lease = _in_thread(lambda: _use(path, lambda conn: conn))
    assert len(_parked(path)) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        lease.execute("SELECT 1")


# (3) 复位失败（借用期间记过语句错误）即物理关闭退役；额度在物理关闭确认之后才归还；下一次借用新开。
def test_a_connection_that_fails_scrubbing_is_closed_before_its_quota_returns(tmp_path, monkeypatch):
    path = tmp_path / "projection.sqlite3"
    _seed(path)
    counter = _Counter(monkeypatch)
    database = Path(os.path.abspath(path))
    order = []
    real_release = sqlite_pool._CapacityLedger.release

    def release(ledger, ticket):
        if ticket.database == database and ticket.state == "open":
            order.append(all(sqlite_pool.physical_sqlite_close_confirmed(conn) for conn in counter.connects))
        return real_release(ledger, ticket)

    monkeypatch.setattr(sqlite_pool._CapacityLedger, "release", release)
    baseline = _held(path)

    def broken(conn):
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("SELECT * FROM missing_table")
        return conn.execute("SELECT count(*) FROM proof").fetchone()[0]

    assert _in_thread(lambda: _use(path, broken)) == 0
    assert _parked(path) == []
    assert order == [True]
    assert _held(path) == baseline
    assert _in_thread(lambda: _use(path)) == 0
    assert len(counter.connects) == 2


# (4) 换库只认 (dev, ino)、代次锁身份与停放代次：任一变化都使停放连接失效、关闭，回到新开路径并重新探库头。
@pytest.mark.parametrize("swap", ["db-inode", "lock-inode", "epoch"])
def test_a_database_swap_invalidates_parked_connections(tmp_path, monkeypatch, swap):
    path = tmp_path / "projection.sqlite3"
    _seed(path)
    replacement = tmp_path / "replacement"
    if swap == "db-inode":
        _seed(replacement)
    counter = _Counter(monkeypatch)
    if swap == "epoch":
        def body(conn):
            recovery_guard.retire_parked_runtime_connections(Path(os.path.abspath(path)))
            return conn.execute("SELECT count(*) FROM proof").fetchone()[0]

        _in_thread(lambda: _use(path, body))
        assert _parked(path) == []  # 借出期间代次变化：归还即关闭，不停放
        assert sqlite_pool.physical_sqlite_close_confirmed(counter.connects[0])
        _in_thread(lambda: _use(path))
    else:
        _in_thread(lambda: _use(path))
        [record] = _parked(path)
        target = path if swap == "db-inode" else path.with_name(path.name + ".generation.lock")
        if swap == "lock-inode":
            replacement.write_bytes(b"")
            os.chmod(replacement, 0o600)
        os.replace(replacement, target)
        _in_thread(lambda: _use(path))
        assert sqlite_pool.physical_sqlite_close_confirmed(record["conn"])
    assert len(counter.connects) == 2
    assert len(counter.probes) == 2


# (5) 恢复仍够得着停放连接：EX 代次门入口退役闲置连接时关掉停放栈里的，EX 随即拿到；
#     待恢复意图让下一次借用（或定期退役）关掉它们并拒绝准入。
@pytest.mark.parametrize("entry", ["exclusive-guard", "next-use", "sweep"])
def test_recovery_still_reaches_and_closes_parked_connections(tmp_path, entry):
    path = tmp_path / "projection.sqlite3"
    _seed(path)
    _in_thread(lambda: _use(path))
    [record] = _parked(path)
    if entry == "exclusive-guard":
        with recovery_guard.runtime_db_generation_guard(path, exclusive=True):
            assert sqlite_pool.physical_sqlite_close_confirmed(record["conn"])
            assert _parked(path) == []
        assert _in_thread(lambda: _use(path)) == 0  # 意图随 EX 正常退出清除，之后照常新开、停放
        assert len(_parked(path)) == 1
        return
    recovery_guard.request_runtime_db_recovery(path)
    try:
        if entry == "next-use":
            with pytest.raises(recovery_guard.RuntimeDatabaseDeferred):
                _in_thread(lambda: _use(path))
        else:
            assert sqlite_pool.retire_idle_connections() >= 1
        assert sqlite_pool.physical_sqlite_close_confirmed(record["conn"])
        assert _parked(path) == []
    finally:
        os.unlink(recovery_guard._intent_path(path))


# (6) 每库、全进程两级上限；停放连接计入 /status 闲置与账本缓存；受压时最先回收；到期由定期退役清理。
def test_parked_connections_are_bounded_visible_and_reclaimed_first(tmp_path, monkeypatch):
    path, other = tmp_path / "projection.sqlite3", tmp_path / "other.sqlite3"
    _seed(path)
    _seed(other)
    counter = _Counter(monkeypatch)
    depth = recovery_guard.SQLITE_PARKED_PER_DB_COUNT + 1

    def nested(level):
        if level:
            with sqlite_scope.scoped_connection(path, False, _opener(path), shared=TAG) as conn:
                conn.execute("SELECT 1").fetchone()
                nested(level - 1)

    _in_thread(lambda: nested(depth))
    assert len(counter.connects) == depth
    assert len(_parked(path)) == recovery_guard.SQLITE_PARKED_PER_DB_COUNT
    assert sum(sqlite_pool.physical_sqlite_close_confirmed(conn) for conn in counter.connects) == 1
    health = sqlite_pool.sqlite_health_snapshot()
    assert health["by_db"][str(Path(os.path.abspath(path)))]["idle"] == recovery_guard.SQLITE_PARKED_PER_DB_COUNT
    assert health["ledger"]["sqlite_cached"] >= recovery_guard.SQLITE_PARKED_PER_DB_COUNT
    assert sqlite_pool._evict_for_refusal(Path(os.path.abspath(path)), "sqlite_connection_capacity_database")
    assert len(_parked(path)) == recovery_guard.SQLITE_PARKED_PER_DB_COUNT - 1
    limit = len(_parked(path))
    monkeypatch.setattr(recovery_guard, "parked_process_capacity", lambda: limit)
    _in_thread(lambda: _use(other))
    assert _parked(other) == []
    before = _held(path)
    assert sqlite_pool.retire_idle_connections(now=time.monotonic() + 3600) >= len(_parked(path))
    assert _parked(path) == []
    assert _held(path) == before - (recovery_guard.SQLITE_PARKED_PER_DB_COUNT - 1)


# (7) 模拟无 dir_fd 的平台（Windows 路径）：替换每个绑定了 _supports_dir_fd 的模块，照样跨线程复用。
def test_reuse_works_when_dir_fd_is_unsupported(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import nofollow_fs

    original = nofollow_fs._supports_dir_fd
    for module in tuple(sys.modules.values()):
        namespace = getattr(module, "__dict__", None)
        if isinstance(namespace, dict) and namespace.get("_supports_dir_fd") is original:
            monkeypatch.setattr(module, "_supports_dir_fd", lambda: False)
    path = tmp_path / "projection.sqlite3"
    _seed(path)
    counter = _Counter(monkeypatch)
    assert _in_thread(lambda: _use(path)) == 0
    assert _in_thread(lambda: _use(path)) == 0
    assert len(counter.connects) == 1


# (8) fork 子进程：继承的停放栈只留引用，不借出也不关闭（不调 SQLite C 接口）；他进程的停放记录同样不借出。
def test_a_fork_child_neither_reuses_nor_closes_inherited_parked_connections(tmp_path, monkeypatch):
    path = tmp_path / "projection.sqlite3"
    _seed(path)
    _in_thread(lambda: _use(path))
    [record] = _parked(path)
    parent = recovery_guard._PARKED
    unclosed = recovery_guard._UNCLOSED_PARKED
    for name in ("_PARKED", "_PARKED_LRU", "_PARKED_BY_PATH", "_PARKED_PATH_COUNTS", "_PARKED_LOCK",
                 "_HELD_LOCK", "_HELD_FEED", "_UNCLOSED_PARKED", "_UNCLOSED_RETIREMENT_CURSOR"):
        monkeypatch.setattr(recovery_guard, name, getattr(recovery_guard, name))
    monkeypatch.setattr(recovery_guard, "_INHERITED_PARKED", [])
    recovery_guard._after_fork()
    assert recovery_guard._PARKED == {} and recovery_guard._UNCLOSED_PARKED == []
    assert not recovery_guard._PARKED_LRU
    assert recovery_guard._INHERITED_PARKED[0] is parent and recovery_guard._INHERITED_PARKED[1] is unclosed
    assert not sqlite_pool.physical_sqlite_close_confirmed(record["conn"])
    assert not recovery_guard._PARKED_BY_PATH and not recovery_guard._PARKED_PATH_COUNTS
    inherited = dict(record, pid=-1)
    recovery_guard._parked_push_locked(record["shared"], inherited)
    assert recovery_guard.checkout_parked_runtime_connection(record["shared"]) is None
    assert not recovery_guard._PARKED and not recovery_guard._PARKED_LRU
    assert not recovery_guard._PARKED_BY_PATH and not recovery_guard._PARKED_PATH_COUNTS
    assert recovery_guard._INHERITED_PARKED[-1][record["shared"]][0] is inherited
    assert not sqlite_pool.physical_sqlite_close_confirmed(record["conn"])


# (9) 并发借出互斥：8 个线程反复借还同一库，同一物理连接同一时刻只在一个线程手里。
def test_concurrent_borrowers_never_share_a_physical_connection(tmp_path):
    path = tmp_path / "projection.sqlite3"
    _seed(path, rows=10)
    in_use, guard, violations, errors = set(), threading.Lock(), [], []

    def body(conn):
        raw = id(_raw(conn))
        with guard:
            if raw in in_use:
                violations.append(raw)
            in_use.add(raw)
        try:
            assert conn.execute("SELECT count(*) FROM proof").fetchone()[0] == 10
            time.sleep(0.001)
        finally:
            with guard:
                in_use.discard(raw)

    def worker():
        try:
            for _ in range(40):
                _use(path, body, timeout=5)
        except BaseException as error:  # noqa: BLE001 交回主线程断言
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert errors == [] and violations == []
    assert 1 <= len(_parked(path)) <= recovery_guard.SQLITE_PARKED_PER_DB_COUNT


# (10) S3-11a-cw：心跳的取消检查里两次 runtime.db 读共用一条连接（原先每拍各新开一次）。
def test_runner_cancellation_check_reads_runtime_db_through_one_connection(tmp_path, monkeypatch):
    from agent_py_agent.agent.subagents.runner_control import runner_attempt_cancelled

    path = tmp_path / "runtime.db"
    with sqlite3.connect(path) as seed:
        seed.execute("CREATE TABLE runs(run_id TEXT, current_attempt_id TEXT)")
        seed.execute("CREATE TABLE attempts(attempt_id TEXT, status TEXT)")
        seed.execute("INSERT INTO runs VALUES ('run-1', 'attempt-1')")
        seed.execute("INSERT INTO attempts VALUES ('attempt-1', 'cancelled')")
    seed.close()
    counter = _Counter(monkeypatch)

    class _Repo:
        def _read(self, sql, value):
            connect = lambda: sqlite3.connect(path, factory=sqlite_scope.sqlite_connection_factory())  # noqa: E731
            with sqlite_scope.scoped_connection(path, False, connect) as conn:
                conn.row_factory = sqlite3.Row
                return conn.execute(sql, (value,)).fetchone()

        def agent_run_for_run_id(self, run_id):
            return self._read("SELECT * FROM runs WHERE run_id=?", run_id)

        def get_attempt(self, attempt_id):
            return self._read("SELECT * FROM attempts WHERE attempt_id=?", attempt_id)

    class _Manager:
        runtime_db = _Repo()

    assert _in_thread(lambda: runner_attempt_cancelled(_Manager(), "run-1", "attempt-1")) is True
    assert len(counter.connects) == 1
    assert all(sqlite_pool.physical_sqlite_close_confirmed(conn) for conn in counter.connects)
