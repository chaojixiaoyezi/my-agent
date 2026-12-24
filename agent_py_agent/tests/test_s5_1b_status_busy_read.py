"""S5-1b：/status 读活动索引撞上写者占锁时有界重读一次，不再因提交或检查点的瞬间锁忙答“未知”。

S0-6 样例 1b 在真实 Gateway 上复现：别的 owner 140 个请求入队、认领期间，旁观 owner 的 /status 约 5% 的读答
CONVERSATION_STATUS_COVERAGE_UNKNOWN（STATUS_ACTIVE_INDEX_UNREADABLE，原因是 “database is locked”）。活动索引的
只读快照原先非阻塞打开，写者提交或最后一个连接关闭做检查点的一瞬间就失败。

锁定：
- 写者占锁期间开始的 /status：首读不可读后有界阻塞重读一次，锁在界内释放即给精确答案（运行中）；
- 锁超过界限仍不放：答未知（不可读缺口），绝不判空闲，并在界内返回；
- 前沿复读撞锁同样有界重读，不把锁忙当成前沿已变；超过界限仍读不到才返回 None。
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from agent_py_agent.agent.gateway_parts import request_active_index
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_s5_1_status_active_index import (
    _drain,
    _record,
    _snapshot,
    _state,
)
from agent_py_agent.tests.test_s5_1_status_active_index import spool as _spool_fixture

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield

# pytest 按名字找夹具：别名导入后在模块级赋值（仓库惯例），参数名不与导入名重名。
spool = _spool_fixture

# 写者在重读开始后多久放锁（秒）：远小于重读界限。
_HOLD_AFTER_RETRY_SECONDS = 0.05
# 判定“在界内返回”的宽松上限（秒）：一次非阻塞读加一次 0.2 s 有界重读，其余是本机开销。
_BOUNDED_RETURN_SECONDS = 2.0


# LLM: 真实写连接切到 EXCLUSIVE 锁定模式并开着一个写事务：WAL 读者此间打开或查询都会遇到 “database is locked”。
#   release() 提交、切回 NORMAL 并再访问一次库，锁才真正放开；幂等。
# 类用途: 在测试里持有活动索引库的独占锁，模拟写者提交或检查点占锁的窗口。
class _ExclusiveHold:
    # 函数用途: 取得独占锁并保持。
    def __init__(self, database):
        # 回收夹具留下的空闲连接，确保独占窗口从本测试取得锁时开始。
        sqlite_pool.invalidate(database)
        self._db = sqlite3.connect(database, timeout=5, check_same_thread=False)
        self._db.execute("PRAGMA locking_mode=EXCLUSIVE")
        self._db.execute("BEGIN EXCLUSIVE")
        self._db.execute("UPDATE active_coverage SET complete=complete WHERE id=1")
        self._lock = threading.Lock()
        self._released = False

    # 函数用途: 放开独占锁并关闭连接（可重复调用）。
    def release(self):
        with self._lock:
            if self._released:
                return
            self._released = True
            self._db.execute("COMMIT")
            self._db.execute("PRAGMA locking_mode=NORMAL")
            self._db.execute("SELECT 1 FROM active_coverage").fetchall()
            self._db.close()


# LLM: 记录活动索引每次只读打开的 (阻塞?, 剩余等待秒)；第一次阻塞重读开始时按需安排放锁，证明首读确在锁内失败。
# 函数用途: 给 private_projection_connection 装一个记录并可在重读时放锁的替身。
def _spy_reads(monkeypatch, hold=None):
    calls = []
    real = request_active_index.private_projection_connection

    def spy(path, *, blocking=True, deadline=None, read_only=False):
        if read_only:
            calls.append((blocking, None if deadline is None else deadline - time.monotonic()))
            if blocking and hold is not None:
                threading.Timer(_HOLD_AFTER_RETRY_SECONDS, hold.release).start()
        return real(path, blocking=blocking, deadline=deadline, read_only=read_only)

    monkeypatch.setattr(request_active_index, "private_projection_connection", spy)
    return calls


# 函数用途: 准备一个本 owner 运行中的请求并让活动索引覆盖完成，返回库路径。
def _running_mine(paths):
    write_json_file_atomic(paths.processing / "mine.json", _record("mine", "alice", status="processing"))
    _drain(paths)
    return paths.root / "request-ready.sqlite3"


# 写者占锁期间开始的 /status：首读锁忙，有界重读等到放锁，给出精确“运行中”。
def test_status_waits_out_a_short_writer_lock_and_answers_exactly(spool, monkeypatch):
    paths, _wakes, root = spool
    hold = _ExclusiveHold(_running_mine(paths))
    calls = _spy_reads(monkeypatch, hold)
    try:
        result, _coverage = _snapshot(paths, root)
    finally:
        hold.release()
    assert result["ok"] is True and _state(result) == "running" and result["request_id"] == "mine", result
    assert calls[0] == (False, None), "第一次仍是非阻塞读"
    retries = [left for blocking, left in calls if blocking]
    assert retries and 0 < retries[0] <= request_active_index._ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS, calls


# 锁超过界限仍不放：答未知（不可读缺口），绝不判空闲，并在界内返回。
def test_status_lock_held_past_the_bound_answers_unknown_within_the_bound(spool, monkeypatch):
    paths, _wakes, root = spool
    hold = _ExclusiveHold(_running_mine(paths))
    calls = _spy_reads(monkeypatch)
    started = time.monotonic()
    try:
        result, coverage = _snapshot(paths, root)
    finally:
        hold.release()
    assert time.monotonic() - started < _BOUNDED_RETURN_SECONDS
    assert coverage == "unknown" and result["coverage_gaps"] == ["STATUS_ACTIVE_INDEX_UNREADABLE"], result
    assert [blocking for blocking, _left in calls] == [False, True], calls


# 前沿复读撞锁：有界重读等到放锁后给出提交前沿；锁超过界限仍不放才返回 None（调用方按“前沿已变”处理）。
def test_frontier_reread_waits_out_a_short_lock(spool, monkeypatch):
    paths, _wakes, _root = spool
    database = _running_mine(paths)
    shards = ("user:alice",)
    expected = request_active_index.read_active_frontiers(paths.inbox, shards)
    assert expected and expected[1] and expected[1][0] > 0

    hold = _ExclusiveHold(database)
    _spy_reads(monkeypatch, hold)
    try:
        assert request_active_index.read_active_frontiers(paths.inbox, shards) == expected
    finally:
        hold.release()

    hold = _ExclusiveHold(database)
    calls = _spy_reads(monkeypatch)
    started = time.monotonic()
    try:
        assert request_active_index.read_active_frontiers(paths.inbox, shards) is None
    finally:
        hold.release()
    assert time.monotonic() - started < _BOUNDED_RETURN_SECONDS
    assert [blocking for blocking, _left in calls] == [False, True], calls
