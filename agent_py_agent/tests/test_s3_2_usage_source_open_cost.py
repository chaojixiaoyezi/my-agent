"""S3-2：用量来源投影每次打开写连接不再重跑建表。

锁定：
- 同一 inode 的建表已在本进程提交且 schema_version 未变时，新的物理连接只设连接级 PRAGMA，不执行任何 CREATE。
- 换库（新 inode）或他处改表（schema_version 变化）后重新走原 DDL，缺的表与索引补回。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import session_list_index, usage_sources
from agent_py_agent.agent.conversation.usage_sources import UsageSourceIndex
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.tests.support.sqlite_lease_assertions import (
    sqlite_cache_room as sqlite_cache_room,
)

pytestmark = pytest.mark.usefixtures("sqlite_cache_room")


@pytest.fixture(autouse=True)
def _fresh_memo(monkeypatch):
    monkeypatch.setattr(session_list_index, "_LIST_PROJECTION_DDL_MEMO",
                        type(session_list_index._LIST_PROJECTION_DDL_MEMO)())


# 函数用途: 记录每条新投影连接执行的 SQL。
@pytest.fixture
def opened_sql(monkeypatch):
    statements: list[list[str]] = []
    real = usage_sources.connect_projection_sqlite

    def connect(path, **kwargs):
        conn = real(path, **kwargs)
        current: list[str] = []
        statements.append(current)
        conn.set_trace_callback(current.append)
        return conn

    monkeypatch.setattr(usage_sources, "connect_projection_sqlite", connect)
    return statements


def _ddl(statements: list[str]) -> list[str]:
    return [sql for sql in statements if sql.lstrip().upper().startswith("CREATE")]


def _write(index: UsageSourceIndex) -> None:
    with index.write_connection() as conn:
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('probe', '1')")


def _schema(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}


def test_reopening_the_write_connection_skips_committed_ddl(tmp_path, opened_sql):
    (tmp_path / "usage").mkdir()
    index = UsageSourceIndex(tmp_path / "usage")
    for attempt in range(3):
        if attempt:
            assert retire_parked_runtime_connections(index.path) == 1
        _write(index)
    first, *later = opened_sql
    assert len(_ddl(first)) == 5
    assert len(later) == 2 and all(not _ddl(opened) for opened in later)
    for opened in opened_sql:
        assert any(sql.upper() == "PRAGMA SYNCHRONOUS=FULL" for sql in opened)


def test_replaced_or_externally_changed_schema_reruns_the_ddl(tmp_path, opened_sql):
    (tmp_path / "usage").mkdir()
    index = UsageSourceIndex(tmp_path / "usage")
    _write(index)
    assert retire_parked_runtime_connections(index.path) == 1
    with closing(sqlite3.connect(index.path)) as conn:
        conn.execute("DROP INDEX sources_epoch")
        conn.commit()
    _write(index)
    assert _ddl(opened_sql[-1]) and "sources_epoch" in _schema(index.path)
    assert retire_parked_runtime_connections(index.path) == 1
    for suffix in ("", "-wal", "-shm"):
        Path(f"{index.path}{suffix}").unlink(missing_ok=True)
    _write(index)
    assert _ddl(opened_sql[-1]) and {"meta", "sources", "sources_window"} <= _schema(index.path)
