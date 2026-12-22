"""活库防线自己的测试：真违规要记下调用位置，正当的打开不能误报。"""
from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

import agent_py_agent
from agent_py_agent.agent.io.sqlite_probe import is_sqlite_file, sqlite_connections_locked_out
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.tests._live_database_guard import LIVE_DATABASES, direct_open_message

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows 用句柄锁，没有这个问题")


# 函数用途: 把一段代码编译成“产品模块”里的函数 run，让防线按产品打开处理它。
def _product(source: str):
    namespace = {}
    file = Path(agent_py_agent.__file__).parent / "agent" / "io" / "made_up.py"
    exec(compile(source, str(file), "exec"), namespace)
    return namespace["run"]


_OPEN = _product("def run(path):\n    open(path, 'rb').close()\n")
_OPEN_BENEATH = _product(
    "import os\ndef run(folder, name):\n    parent = os.open(folder, os.O_RDONLY)\n"
    "    os.close(os.open(name, os.O_RDONLY, dir_fd=parent))\n    os.close(parent)\n")


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "local.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE facts(value TEXT)")
        yield path
    assert LIVE_DATABASES.take() == []


@pytest.mark.parametrize("suffix", ["", "-shm"])
@pytest.mark.parametrize("beneath", [False, True])
def test_a_new_direct_open_is_reported_with_its_call_site(database, suffix, beneath):
    name = database.name + suffix
    if beneath:
        _OPEN_BENEATH(database.parent, name)
    else:
        _OPEN(str(database) + suffix)
    [opened] = LIVE_DATABASES.take()
    assert opened.splitlines()[0] == str(database) + suffix and "agent/io/made_up.py:" in opened
    message = direct_open_message([opened], "test_example")
    assert "agent/io/made_up.py:" in message and "stat_regular_file_beneath" in message


def test_legitimate_opens_are_not_reported(database, tmp_path):
    Path(database).read_bytes()  # 测试代码自己读库
    _OPEN(str(database) + "-wal")  # -wal 上没有 SQLite 记录锁
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "local.db").write_bytes(b"")
    _OPEN(str(tmp_path / "other" / "local.db"))  # 同名，但本进程没连过
    _OPEN_BENEATH(tmp_path / "other", "local.db")
    (tmp_path / "notes.db").write_text("只是名字像库的文本")
    assert not is_sqlite_file(tmp_path / "notes.db")
    _OPEN(str(tmp_path / "notes.db"))
    assert is_sqlite_file(database)
    assert ensure_private_sqlite_birth(tmp_path / "born.sqlite3")


def test_the_owner_of_a_replacement_may_read_the_original(tmp_path):
    path = tmp_path / "runtime.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE facts(value TEXT)")
    with runtime_db_generation_guard(path, exclusive=True, create_intent=False):
        with sqlite_connections_locked_out(path):
            pass
        _OPEN(str(path))
    assert LIVE_DATABASES.take() == []
    _OPEN(str(path))
    assert len(LIVE_DATABASES.take()) == 1
    os.stat(path, follow_symlinks=False)
