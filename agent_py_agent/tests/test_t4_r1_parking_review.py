"""第 4 批三方盲审 R1：跨线程停放连接（S3-11a/b）的四处加固。

- T4-03：停放不归还额度票据。停放成功要通知容量账本，FIFO 里等同库额度的准入者醒来回收这条停放连接再准入，
  不睡满准入期限（与 S3 复审 D-P1-2 修过的池归还同型）。
- T4-02：停放代次表不再只增不删。退役时该库已无活连接就删表项；代次取全局单调序号，删后重建的表项不会回到旧值（不
  ABA）；关闭未确认的记录在停放锁内登记。
- T4-10：原生打开前后库被原位替换（绕过代次门）时，连接不能盖上新库的身份去停放；观测索引借用后发现身份变了，
  放弃的连接不停放。
- T4-11：自有作用域里 prepare 抛出非 sqlite3.Error 的普通异常时，这条连接按借用失败退役（不缓存、不停放）。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import observation_index as observation_module
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.runtime_db import recovery_guard

TAG = "t4-r1-test"
_WAIT = 0.8


@pytest.fixture(autouse=True)
def _drain_parked():
    # Q-26：同进程先跑的测试留下的闲置连接会占满进程缓存额度，导致本文件停放被拒；用例前按闲置期限回收一遍。
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)
    yield
    parked = getattr(recovery_guard, "_PARKED", {})
    for path in {key[0] for key in tuple(parked)}:
        recovery_guard.retire_parked_runtime_connections(path)


@pytest.fixture
def one_per_database(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", _WAIT)


def _seed(path, rows=0):
    with sqlite3.connect(path) as seed:
        seed.execute("PRAGMA journal_mode=WAL")
        seed.execute("CREATE TABLE IF NOT EXISTS proof(value INTEGER)")
        seed.executemany("INSERT INTO proof VALUES (?)", [(value,) for value in range(rows)])
    seed.close()


def _opener(path, read_only=False):
    return lambda: sqlite_scope.connect_projection_sqlite(path, read_only=read_only, timeout=0)


def _use(path, body=None, *, read_only=False):
    with sqlite_scope.scoped_connection(path, read_only, _opener(path, read_only), shared=TAG) as conn:
        if body is None:
            return conn.execute("SELECT count(*) FROM proof").fetchone()[0]
        return body(conn)


def _in_thread(function):
    thread, box = _start(function)
    thread.join(60)
    assert not thread.is_alive()
    if "error" in box:
        raise box["error"]
    return box["value"]


def _start(function):
    box = {}

    def run():
        started = time.monotonic()
        try:
            box["value"] = function()
        except BaseException as error:  # noqa: BLE001 交回主线程断言
            box["error"] = error
        box["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=run)
    thread.start()
    return thread, box


# 函数用途: 在另一个线程里借出一条可停放连接并一直占着，release 置位后归还（归还即停放或关闭）。
def _hold(path, holding, release):
    def body(conn):
        conn.execute("SELECT count(*) FROM proof").fetchone()
        holding.set()
        assert release.wait(10)
        return "returned"

    return lambda: _use(path, body)


def _parked(path, *, read_only=None):
    target = Path(os.path.abspath(path))
    with recovery_guard._PARKED_LOCK:
        return [record for key, stack in recovery_guard._PARKED.items()
                if key[0] == target and read_only in (None, key[1]) for record in stack]


def _count_connects(monkeypatch, path, mode):
    opened = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        address = str(args[0]) if args else ""
        if path.name in address and f"mode={mode}" in address:
            opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return opened


# T4-03：唯一的同库额度被借出占着，准入者在 FIFO 里等；借出方归还即停放（票据仍占着），停放的进展通知唤醒等待者，
#   它回收这条停放连接后准入，用时远小于准入期限。
def test_parking_wakes_a_capacity_waiter_that_then_evicts_the_parked_connection(tmp_path, one_per_database):
    path = tmp_path / "capacity.sqlite3"
    _seed(path)
    holding, release = threading.Event(), threading.Event()
    holder, held = _start(_hold(path, holding, release))
    assert holding.wait(10)
    waiter, box = _start(lambda: sqlite_pool.open_budgeted_sqlite(path).close() or "opened")
    time.sleep(0.15)
    assert waiter.is_alive(), "唯一额度被借出占着：准入者在 FIFO 里等"
    release.set()
    holder.join(10)
    waiter.join(10)
    assert held.get("value") == "returned", held
    assert box.get("value") == "opened", box
    assert box["elapsed"] < _WAIT * 0.75, "等待者被停放唤醒并回收了它，没有睡到准入期限"
    assert _parked(path) == []


# T4-02：退役一个本进程没有活连接的库，不在代次表里留项（每线程临时库退役一次留一项、永不删除的增长）。
def test_retiring_databases_without_live_connections_keeps_no_epoch_entries(tmp_path):
    paths = [Path(os.path.abspath(tmp_path / f"retired-{index}.sqlite3")) for index in range(20)]
    for path in paths:
        recovery_guard.retire_parked_runtime_connections(path)
    assert not any(path in recovery_guard._PARKED_EPOCHS for path in paths)


# T4-02：退役时仍有借出中的连接，表项保留（它归还时不再停放）；下一次无活连接的退役删掉表项；删后再退役拿到的
#   是更大的新值，不会与删表项之前的值相等（每库各自加一的旧实现删后会从 1 重新数起，旧连接的代次可能再相等）。
def test_epoch_entries_outlive_borrowed_connections_and_never_repeat(tmp_path):
    path = tmp_path / "busy.sqlite3"
    _seed(path)
    target = Path(os.path.abspath(path))

    def retire_while_borrowed():
        holding, release = threading.Event(), threading.Event()
        thread, box = _start(_hold(path, holding, release))
        assert holding.wait(10)
        recovery_guard.retire_parked_runtime_connections(target)
        value = recovery_guard._PARKED_EPOCHS.get(target)
        release.set()
        thread.join(10)
        assert box.get("value") == "returned", box
        return value

    first = retire_while_borrowed()
    assert first is not None, "借出中的连接还活着，表项保留"
    assert _parked(path) == [], "退役之前借出的连接归还时不再停放"
    recovery_guard.retire_parked_runtime_connections(target)
    assert target not in recovery_guard._PARKED_EPOCHS, "该库已无活连接，删掉表项"
    second = retire_while_borrowed()
    assert second is not None and second > first, "删后重建的表项取全局更大的新值"
    assert _parked(path) == []


# T4-02：关闭未确认（close 返回后连接仍可用）的停放记录在停放锁内登记，与退役里对同一张表的扫描、摘除互斥。
def test_an_unconfirmed_parked_close_registers_under_the_parked_lock(monkeypatch):
    class _NotClosing:
        @staticmethod
        def close(conn):
            return None

        in_transaction = property(lambda self: False)

    monkeypatch.setattr(recovery_guard, "sqlite3",
                        SimpleNamespace(Connection=_NotClosing, ProgrammingError=sqlite3.ProgrammingError))
    unclosed = []
    monkeypatch.setattr(recovery_guard, "_UNCLOSED_PARKED", unclosed)
    record = {"conn": object(), "path": Path(os.path.abspath("t4-unclosed.sqlite3")), "pid": os.getpid()}
    done = threading.Event()

    def close():
        assert recovery_guard._close_parked(record) is False
        done.set()

    with recovery_guard._PARKED_LOCK:
        thread = threading.Thread(target=close)
        thread.start()
        assert not done.wait(0.3), "登记未确认关闭要等停放锁"
        assert unclosed == []
    thread.join(10)
    assert done.is_set() and unclosed == [record]


# T4-10：库头探针（它按路径当前身份找这次打开的 FD）已过、标记可停放之前，库被原位替换（绕过代次门）。连接拿着
#   旧 inode，不能盖上新库的身份去停放；之后在新库上新开的连接照常工作、照常停放。
def test_a_database_replaced_between_open_and_marking_is_never_parked(tmp_path, monkeypatch):
    path = tmp_path / "replaced.sqlite3"
    _seed(path, rows=2)
    real_mark = sqlite_scope.mark_runtime_connection_shareable
    replaced = []

    def mark(conn, key, **options):
        if not replaced:
            copy = tmp_path / "replacement.sqlite3"
            shutil.copyfile(path, copy)
            os.replace(copy, path)
            replaced.append(True)
        return real_mark(conn, key, **options)

    monkeypatch.setattr(sqlite_scope, "mark_runtime_connection_shareable", mark)
    assert _in_thread(lambda: _use(path)) == 2
    assert replaced, "替换确实发生在打开之后、标记之前"
    assert _parked(path) == [], "打开前后身份不同的连接不停放"
    assert _in_thread(lambda: _use(path)) == 2
    assert len(_parked(path)) == 1, "新库上新开的连接照常停放"


# T4-10：观测索引只读快路借用之后发现库身份已变，放弃的那条连接不停放（原先正常退出、被停放）。
def test_an_observation_borrow_whose_database_changed_is_not_parked(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    (store.storage.observations_dir / "seed.jsonl").touch()
    index = store.observations._index
    assert index.pending(20) == []
    keeper = sqlite3.connect(index.path, check_same_thread=False)
    keeper.execute("SELECT 1 FROM meta").fetchone()
    real_identity = observation_module._identity
    calls = []

    def identity(path):
        value = real_identity(path)
        if Path(path) == Path(index.path):
            calls.append(value)
            if len(calls) == 2 and value is not None:
                return (value[0], value[1] + 1, *value[2:])
        return value

    monkeypatch.setattr(observation_module, "_identity", identity)

    def borrow():
        with index._read_connection() as conn:
            return conn

    before = len(_parked(index.path, read_only=True))
    try:
        assert _in_thread(borrow) is None
    finally:
        keeper.close()
    assert len(calls) == 2, "借用前后各核一次身份"
    # 借用要么新开一条、要么借走一条停放的只读连接；放弃之后两种情况都不放回停放栈。
    assert len(_parked(index.path, read_only=True)) == max(0, before - 1), "放弃的只读连接没有停放"


# T4-11：自有作用域里 prepare 做了一半后抛出普通 ValueError：这条连接退役，同一作用域的下一次借用新开一条，
#   失败的那条已物理关闭、不会在作用域结束时停放。
def test_a_failed_prepare_inside_an_owned_scope_retires_its_connection(tmp_path, monkeypatch):
    path = tmp_path / "prepared.sqlite3"
    _seed(path, rows=1)
    opened = _count_connects(monkeypatch, path, "rw")

    def refuse(conn):
        conn.execute("SELECT 1").fetchone()
        raise ValueError("prepare refused this borrow")

    def borrow(prepare):
        with sqlite_scope.scoped_connection(path, False, _opener(path), shared=TAG, prepare=prepare) as conn:
            return conn.execute("SELECT count(*) FROM proof").fetchone()[0]

    def run():
        with sqlite_scope.sqlite_connection_scope(True):
            with pytest.raises(ValueError, match="prepare refused"):
                borrow(refuse)
            return borrow(lambda conn: None)

    assert _in_thread(run) == 1
    assert len(opened) == 2, "prepare 失败的连接不留在作用域里给下一次借用"
    assert sqlite_pool.physical_sqlite_close_confirmed(opened[0])
    assert [record["conn"] for record in _parked(path)] == [opened[1]]
