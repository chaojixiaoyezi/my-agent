"""S3-11b：把逐次借用的工作移到借用处（prepare），观测/插话/用量只读快路与插话写路径因此可以声明复用并跨线程停放。

S3-10h 的结论：作用域缓存命中或停放借出时不调用开启方的工厂，工厂里的逐次借用工作（BEGIN、按 blocking 与期限的
busy_timeout、meta 探测、插话的 generation 复核与安装）会被跳过，所以这些开启方一直未声明，每次借用都新开一条物理连接。
S3-11b 把这些工作放进 scoped_connection 的 prepare：每次借用（新开、作用域命中、停放借出）都在 yield 之前、在与工厂
相同的错误区里执行，工厂只做固定设置。

锁定：
- 复用（作用域命中、跨线程停放）的快路借用与新开等价：自己的读事务（快照钉在借出时刻，借出后的提交本次借用看不见、
  下一次借用看见）、自己的 busy_timeout（按本次 blocking），而且三次借用只开一条只读物理连接。
- 复用的插话写借用：busy_timeout 按本次 blocking、synchronous=FULL、写事务在借用处；别的写者改了 generation 后，下一次
  （复用的）借用照样复核并重装，与新开一样；三次借用只开一条读写物理连接。
- prepare 里的结构错误走与工厂错误相同的可重建投影恢复：恢复一次、换新连接重借、本次借用照常拿到连接，坏连接已关闭。
- 只读快路在复用连接上遇到 CORRUPT/NOTADB 照旧退回写路径（给 None、撤销安装记录、登记恢复意图、连接关闭不停放）；
  损坏意图未消费时照旧给 None，并且关掉该库停放的连接。
- prepare 失败的连接从不停放；作用域键带开启方标签：同一库、同一只读标志的两个开启方各用各的连接，互不串用设置。
- 全进程停放总数上限取连接账本当前生效的进程缓存上限（S3-6 容量画像可调大），不再另设固定 48；停放本来就计入账本缓存。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import guidance_pending_index as guidance_module
from agent_py_agent.agent.conversation import observation_index as observation_module
from agent_py_agent.agent.io import sqlite_pool, sqlite_recovery, sqlite_scope
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.tests.support.sqlite_lease_assertions import (
    sqlite_cache_room as sqlite_cache_room,
)


@pytest.fixture(autouse=True)
def _drain_parked():
    yield
    parked = getattr(recovery_guard, "_PARKED", {})
    for path in {key[0] for key in tuple(parked)}:
        recovery_guard.retire_parked_runtime_connections(path)


def _index(store, kind):
    return store.observations._index if kind == "observation" else store.guidance.ledger.pending_index()


def _seeded_index(tmp_path, kind):
    store = ConversationStore(tmp_path / "conversations")
    if kind == "observation":
        (store.storage.observations_dir / "seed.jsonl").touch()
    else:
        store.storage.guidance_path("thread", "target").touch()
    return _index(store, kind)


def _query(index, kind):
    return index.pending(20) if kind == "observation" else index.rows("thread", "target", 20, False)[0]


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


def _raw(conn):
    """租期背后的物理连接；未声明（父提交）时借用者拿到的就是物理连接本身。"""
    return getattr(conn, "_target", conn)


def _parked(path):
    target = Path(os.path.abspath(path))
    with recovery_guard._PARKED_LOCK:
        return [record for key, stack in recovery_guard._PARKED.items() if key[0] == target for record in stack]


def _run(where, borrows):
    """owned-scope：同一线程的一个自有作用域里依次借用；across-threads：每次借用各在一个新线程里（无作用域，靠停放复用）。"""
    if where == "owned-scope":
        with sqlite_scope.sqlite_connection_scope(True):
            return [borrow() for borrow in borrows]
    return [_in_thread(borrow) for borrow in borrows]


# (1) 复用的快路借用与新开等价：自己的读事务、自己的 busy_timeout；三次借用只开一条只读物理连接。
@pytest.mark.parametrize("where", ["owned-scope", "across-threads"])
@pytest.mark.parametrize("kind", ["observation", "guidance"])
@pytest.mark.usefixtures("sqlite_cache_room")
def test_reused_fast_path_borrow_runs_its_own_read_transaction_and_busy_timeout(tmp_path, monkeypatch, kind, where):
    index = _seeded_index(tmp_path, kind)
    assert _query(index, kind) == []
    # 外部写者让 -wal/-shm 留在盘上（快路前提），并在借用中途提交，检验每次借用的快照。
    keeper = sqlite3.connect(index.path, check_same_thread=False)
    keeper.execute("SELECT 1 FROM meta").fetchone()
    reads = _count_connects(monkeypatch, index.path, "ro")
    inserted = []

    def borrow(blocking):
        def run():
            with index._read_connection(blocking=blocking) as conn:
                assert conn is not None
                # 借用处已探过 meta，快照钉在借出时刻：借出之后、首条查询之前的提交，本次借用也看不见。
                keeper.execute("INSERT INTO acks VALUES (?, 1)", (f"ack-{len(inserted)}-a",))
                keeper.commit()
                before = conn.execute("SELECT count(*) FROM acks").fetchone()[0]
                keeper.execute("INSERT INTO acks VALUES (?, 1)", (f"ack-{len(inserted)}-b",))
                keeper.commit()
                inserted.append(1)
                during = conn.execute("SELECT count(*) FROM acks").fetchone()[0]
                return (conn.in_transaction, conn.execute("PRAGMA busy_timeout").fetchone()[0], before, during,
                        _raw(conn))
        return run

    try:
        seen = _run(where, [borrow(True), borrow(False), borrow(True)])
    finally:
        keeper.close()
    assert [item[:4] for item in seen] == [(True, 5000, 0, 0), (True, 0, 2, 2), (True, 5000, 4, 4)], \
        "每次借用都在自己的读事务里（快照钉在借出时刻、下一次借用看见其间提交），忙等上限按本次 blocking"
    assert seen[0][4] is seen[1][4] is seen[2][4], "三次借用用的是同一条物理连接"
    assert len(reads) == 1, "只读快路只新开一次"


# (2) 复用的插话写借用：busy_timeout 按本次 blocking、synchronous=FULL、写事务在借用处；
#     别的写者改了 generation 后，下一次借用照样复核并重装（与新开一样）；三次借用只开一条读写物理连接。
@pytest.mark.parametrize("where", ["owned-scope", "across-threads"])
def test_reused_guidance_write_borrow_keeps_its_own_timeout_and_rechecks_generation(tmp_path, monkeypatch, where):
    index = _index(ConversationStore(tmp_path / "conversations"), "guidance")
    assert _query(index, "guidance") == []
    writes = _count_connects(monkeypatch, index.path, "rw")

    def borrow(blocking, foreign=False):
        def run():
            if foreign:
                # 另一版本的写者把投影代次改成别的值（连接此刻闲置在作用域里或停放着）。
                other = sqlite3.connect(index.path)
                other.execute("UPDATE meta SET value='guidance_pending.v0' WHERE key='generation'")
                other.commit()
                other.close()
            with index._connection(blocking=blocking) as conn:
                state = (conn.in_transaction, conn.execute("PRAGMA busy_timeout").fetchone()[0],
                         conn.execute("PRAGMA synchronous").fetchone()[0],
                         index._get(conn, "generation", ""), conn.execute("SELECT count(*) FROM acks").fetchone()[0],
                         _raw(conn))
                conn.execute("INSERT INTO acks VALUES (?, 1)", (f"ack-{blocking}-{foreign}",))
                return state
        return run

    seen = _run(where, [borrow(True), borrow(False), borrow(True, foreign=True)])
    assert [item[:5] for item in seen] == [
        (True, 5000, 2, "guidance_pending.v1", 0),
        (True, 0, 2, "guidance_pending.v1", 1),
        (True, 5000, 2, "guidance_pending.v1", 0),  # 代次不符：投影表重建，之前的定位行丢弃
    ]
    assert seen[0][5] is seen[1][5] is seen[2][5]
    assert len(writes) <= 1, "读写路径至多新开一次（_query 停放的那条也可借出）"


# (3) prepare 里的结构错误与工厂错误同路：登记意图、恢复一次、换新连接重借，本次借用照常拿到连接；坏连接已关闭。
def test_structural_error_in_a_reused_borrows_prepare_is_rebuilt_before_yield(tmp_path, monkeypatch):
    index = _index(ConversationStore(tmp_path / "conversations"), "guidance")
    assert _query(index, "guidance") == []
    recoveries, armed = [], [False]
    real_get = guidance_module.GuidancePendingIndex._get

    def get(self, conn, key, default="0"):
        if armed[0] and key == "generation":
            armed[0] = False
            error = sqlite3.DatabaseError("database disk image is malformed")
            error.sqlite_errorcode, error.sqlite_errorname = sqlite3.SQLITE_CORRUPT, "SQLITE_CORRUPT"
            raise error
        return real_get(self, conn, key, default)

    def recover(path, *, automatic, rebuild_projection):
        recoveries.append((Path(path), automatic, rebuild_projection))
        os.unlink(recovery_guard._intent_path(path))  # 真实恢复成功时 EX 退出即清除意图
        return {"status": "recovered"}

    monkeypatch.setattr(guidance_module.GuidancePendingIndex, "_get", get)
    monkeypatch.setattr(sqlite_recovery, "recover_sqlite_database", recover)
    with sqlite_scope.sqlite_connection_scope(True):
        with index._connection() as conn:
            first = _raw(conn)
        armed[0] = True
        with index._connection() as conn:
            second = _raw(conn)
            conn.execute("INSERT INTO acks VALUES ('after-rebuild', 1)")
        with index._connection() as conn:
            third = _raw(conn)
            assert conn.execute("SELECT at FROM acks WHERE id='after-rebuild'").fetchone()[0] == 1
    assert recoveries == [(index.path, True, index._projection_rebuild_proof)]
    assert second is not first and third is second, "坏连接退役，恢复后的新连接被后续借用复用"
    assert sqlite_pool.physical_sqlite_close_confirmed(first)
    assert not recovery_guard.runtime_db_recovery_pending(index.path)


# (4) 只读快路在复用连接上遇到 CORRUPT/NOTADB：照旧给 None（退回写路径）、撤销安装记录、登记恢复意图，连接关闭不停放。
@pytest.mark.parametrize("code", [sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB], ids=["corrupt", "notadb"])
def test_reused_fast_path_corruption_still_falls_back_and_never_parks(tmp_path, monkeypatch, code):
    index = _seeded_index(tmp_path, "observation")
    assert _query(index, "observation") == []
    keeper = sqlite3.connect(index.path)
    keeper.execute("SELECT 1 FROM meta").fetchone()
    armed = [False]
    original = observation_module.scoped_connection

    def scoped(*args, prepare=None, **kwargs):
        def failing(conn):
            if armed[0]:
                armed[0] = False
                error = sqlite3.DatabaseError("projection SQLite page is invalid")
                error.sqlite_errorcode = code
                raise error
            return prepare(conn)
        return original(*args, prepare=failing if prepare is not None else None, **kwargs)

    monkeypatch.setattr(observation_module, "scoped_connection", scoped)
    try:
        with index._read_connection() as conn:
            physical = _raw(conn)
        assert [record["conn"] for record in _parked(index.path) if record["shared"][1] is True] == [physical]
        armed[0] = True
        with index._read_connection() as conn:
            assert conn is None
        identity = observation_module._identity(index.path)
        with observation_module._INSTALLED_LOCK:
            assert (str(index.path), *identity[:2]) not in observation_module._INSTALLED
        assert sqlite_pool.physical_sqlite_close_confirmed(physical)
        assert [record for record in _parked(index.path) if record["shared"][1] is True] == []
        assert recovery_guard.runtime_db_corruption_recovery_pending(index.path)
    finally:
        keeper.close()
        intent = recovery_guard._intent_path(index.path)
        if os.path.lexists(intent):
            os.unlink(intent)


# (5) 损坏意图未消费时快路照旧给 None（让写路径消费意图），并关掉该库停放着的连接。
def test_pending_corruption_intent_still_yields_none_and_retires_parked_reads(tmp_path):
    index = _seeded_index(tmp_path, "guidance")
    assert _query(index, "guidance") == []
    keeper = sqlite3.connect(index.path)
    keeper.execute("SELECT 1 FROM meta").fetchone()
    try:
        physical = _in_thread(lambda: _read_and_return_raw(index))
        assert physical in [record["conn"] for record in _parked(index.path)]
        recovery_guard.request_runtime_db_recovery(index.path, reason="sqlite_structural_error")
        try:
            assert _in_thread(lambda: _read_and_return_raw(index)) is None
            assert sqlite_pool.physical_sqlite_close_confirmed(physical)
            assert _parked(index.path) == []
        finally:
            os.unlink(recovery_guard._intent_path(index.path))
    finally:
        keeper.close()


def _read_and_return_raw(index):
    with index._read_connection(blocking=False) as conn:
        return None if conn is None else _raw(conn)


# (6) prepare 失败的借用从不停放：异常照旧上抛，物理连接关闭，下一次借用新开。
def test_a_borrow_whose_prepare_fails_is_never_parked(tmp_path, monkeypatch):
    path = tmp_path / "projection.sqlite3"
    with sqlite3.connect(path) as seed:
        seed.execute("PRAGMA journal_mode=WAL")
        seed.execute("CREATE TABLE proof(value INTEGER)")
    seed.close()
    opened = _count_connects(monkeypatch, path, "rw")

    def connect():
        return sqlite_scope.connect_projection_sqlite(path, timeout=0, reusable=True)

    def busy(conn):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    def borrow(prepare):
        with sqlite_scope.scoped_connection(path, False, connect, shared="s3-11b", prepare=prepare) as conn:
            return conn.execute("SELECT count(*) FROM proof").fetchone()[0]

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        _in_thread(lambda: borrow(busy))
    assert _parked(path) == []
    assert sqlite_pool.physical_sqlite_close_confirmed(opened[0])
    assert _in_thread(lambda: borrow(lambda conn: None)) == 0
    assert len(opened) == 2 and len(_parked(path)) == 1


# (7) 作用域键带开启方标签：同一库、同一只读标志的两个开启方各用各的物理连接，工厂里的固定设置互不串用。
@pytest.mark.parametrize("where", ["owned-scope", "across-threads"])
def test_two_openers_of_one_database_never_share_a_connection(tmp_path, monkeypatch, where):
    path = tmp_path / "projection.sqlite3"
    with sqlite3.connect(path) as seed:
        seed.execute("PRAGMA journal_mode=WAL")
        seed.execute("CREATE TABLE proof(value INTEGER)")
    seed.close()
    opened = _count_connects(monkeypatch, path, "ro")

    def opener(cache_pages):
        def connect():
            conn = sqlite_scope.connect_projection_sqlite(path, read_only=True, timeout=0, reusable=True)
            conn.execute(f"PRAGMA cache_size={cache_pages}")
            return conn
        return connect

    def borrow(tag, cache_pages):
        def run():
            with sqlite_scope.scoped_connection(path, True, opener(cache_pages), shared=tag) as conn:
                return conn.execute("PRAGMA cache_size").fetchone()[0], _raw(conn)
        return run

    keeper = sqlite3.connect(path)  # 让 WAL 设施留在盘上，只读连接无需新建 -shm
    keeper.execute("SELECT 1 FROM proof").fetchone()
    try:
        seen = _run(where, [borrow("first", -111), borrow("second", -222), borrow("first", -111), borrow("second", -222)])
    finally:
        keeper.close()
    assert [item[0] for item in seen] == [-111, -222, -111, -222]
    assert seen[0][1] is seen[2][1] and seen[1][1] is seen[3][1] and seen[0][1] is not seen[1][1]
    assert len(opened) == 2


# LLM: 只换账本的生效上限对象（monkeypatch 退出时还原），不改常数；停放上限必须随之变化，不能停在固定值。
# 函数用途: 锁定停放总数上限跟随账本的进程缓存上限（常数与容量画像取大）。
def test_process_park_bound_follows_the_ledger_cache_cap(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._AppliedSqliteLimits())
    assert recovery_guard.parked_process_capacity() == sqlite_pool.SQLITE_CACHE_PER_PROCESS_COUNT, "未 apply 画像时取常数"
    raised = sqlite_pool.SQLITE_CACHE_PER_PROCESS_COUNT * 2
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS",
                        sqlite_pool._AppliedSqliteLimits(cache_per_process=raised, source="test"))
    assert recovery_guard.parked_process_capacity() == raised, "容量画像调大缓存上限时停放上限随之调大"
    assert not hasattr(recovery_guard, "SQLITE_PARKED_PER_PROCESS_COUNT"), "不再另设固定的全进程停放上限"
