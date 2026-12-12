"""S3-1：受跟踪 SQLite 连接与游标的每条语句热路径不经 super()。

锁定：
- 五个热路径方法（游标 execute/executemany/executescript，连接 cursor/close）的字节码不加载 super。
- 显式基类调用只在单继承链上与 super 等价：普查全部已导入的子类，MRO 中受跟踪类之后都紧接 sqlite3 的基类
  （混入类可以排在受跟踪类之前，如容量归还的 _CapacityBoundSqlite）。
- 容量混入类的 close 仍然协作：受跟踪的独立短连接关闭时既走受跟踪关闭，也归还容量。
"""
from __future__ import annotations

import sqlite3

import pytest

from agent_py_agent.agent.io import readonly_sqlite, sqlite_pool
from agent_py_agent.agent.io.sqlite_connection import TrackedSQLiteConnection, _TrackedSQLiteCursor
from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.subagents.services.persistence import run_index

# 定义生产子类的模块：导入后 __subclasses__ 才能普查到它们。
_SUBCLASS_MODULES = (readonly_sqlite, sqlite_pool, schema, run_index)


def _all_subclasses(cls):
    pending, seen = [cls], []
    while pending:
        for sub in pending.pop().__subclasses__():
            if sub not in seen:
                seen.append(sub)
                pending.append(sub)
    return seen


@pytest.mark.parametrize("method", [
    _TrackedSQLiteCursor.execute, _TrackedSQLiteCursor.executemany, _TrackedSQLiteCursor.executescript,
    TrackedSQLiteConnection.cursor, TrackedSQLiteConnection.close,
], ids=lambda method: method.__qualname__)
def test_hot_path_methods_do_not_use_super(method):
    assert "super" not in method.__code__.co_names


@pytest.mark.parametrize(("tracked", "base"), [(TrackedSQLiteConnection, sqlite3.Connection),
                                               (_TrackedSQLiteCursor, sqlite3.Cursor)])
def test_every_subclass_keeps_the_sqlite3_base_right_after_the_tracked_class(tracked, base):
    assert all(module is not None for module in _SUBCLASS_MODULES)
    assert tracked.__mro__ == (tracked, base, object)
    subclasses = _all_subclasses(tracked)
    if tracked is TrackedSQLiteConnection:
        assert {cls.__name__ for cls in subclasses} >= {
            "_BudgetedTrackedSQLiteConnection", "_ProjectionSQLiteConnection", "_RuntimeReadConnection",
            "_RunIndexConnection"}
    for cls in subclasses:
        mro = cls.__mro__
        assert mro[mro.index(tracked) + 1] is base, (cls, mro)


def test_budgeted_tracked_connection_still_closes_cooperatively(tmp_path, monkeypatch):
    from agent_py_agent.agent.runtime_db import recovery_guard

    released, original = [], recovery_guard.release_closed_runtime_connection

    def observed(connection):
        released.append(type(connection).__name__)
        return original(connection)

    monkeypatch.setattr(recovery_guard, "release_closed_runtime_connection", observed)
    connection = sqlite_pool.open_budgeted_sqlite(tmp_path / "budgeted.db", factory=TrackedSQLiteConnection)
    assert connection._capacity_ticket is not None and isinstance(connection, TrackedSQLiteConnection)
    assert connection.execute("SELECT 1").fetchone() == (1,)
    connection.close()
    # 混入类的 super().close() 先走受跟踪关闭（登记释放），物理关闭确认后才归还容量。
    assert released == ["_BudgetedTrackedSQLiteConnection"]
    assert connection._capacity_ticket is None and sqlite_pool.physical_sqlite_close_confirmed(connection)


@pytest.mark.parametrize(("method", "args"), [
    ("execute", ("SELECT 1",)),
    ("executemany", ("INSERT INTO sample VALUES (?)", [(1,), (2,)])),
    ("executescript", ("INSERT INTO sample VALUES (3);",)),
])
@pytest.mark.parametrize("reuse", [False, True], ids=["connection", "reused-cursor"])
def test_shortcut_tracks_cursor_and_first_error(method, args, reuse):
    from contextlib import closing

    with closing(sqlite3.connect(":memory:", factory=TrackedSQLiteConnection)) as conn:
        conn.execute("CREATE TABLE sample (v INTEGER)")
        direct = conn.cursor()
        assert type(direct) is _TrackedSQLiteCursor
        shortcut = getattr(conn, method)(*args)
        assert isinstance(shortcut, sqlite3.Cursor)
        assert shortcut in conn._lease_cursors and direct in conn._lease_cursors
        with pytest.raises(sqlite3.OperationalError) as exc:
            getattr(shortcut if reuse else conn, method)("INVALID SQL", *args[1:])
        assert conn._lease_error is exc.value
        with pytest.raises(sqlite3.OperationalError):
            direct.execute("INVALID DIRECT")
        assert conn._lease_error is exc.value
        conn.close_lease_cursors()
        for cursor in (shortcut, direct):
            with pytest.raises(sqlite3.ProgrammingError):
                cursor.fetchone()
