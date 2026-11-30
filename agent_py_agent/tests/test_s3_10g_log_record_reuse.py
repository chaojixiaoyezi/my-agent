"""S3-10g：本库记一条记录（写记录、读回结果、记事件）只开一条连接。

A/B #3（30 会话 × 8 分钟，3.14t）里子代理派工线程每回合仍有约 9 次本库 connect 来自 log_record 的三步：
upsert_record、读回结果的 get_record、record_event 各开一条（线程没有连接作用域）。停止处理线程同样如此。

锁定：
- 没有作用域时，一次 log_record 只开一条本库连接，返回后不留作用域；记录与事件照常落库；
- 调用方已有自有作用域时并入：连续两次 log_record 共用同一条（守护）。
"""
from __future__ import annotations

import sqlite3
from contextlib import nullcontext

import pytest

from agent_py_agent.agent.io import sqlite_scope
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.tests.support.sqlite_lease_assertions import (
    sqlite_cache_room as sqlite_cache_room,
)

pytestmark = pytest.mark.usefixtures("sqlite_cache_room")


@pytest.mark.parametrize("caller_scope", [False, True], ids=["no-scope", "caller-scope"])
def test_log_record_opens_one_local_store_connection(tmp_path, monkeypatch, caller_scope):
    local_db = tmp_path / "local.db"
    store = LocalStore(local_db)
    store.log_record(source_type="probe", source_id="warm", title="warm", content="schema births")
    opened, records = [], []
    real_connect = sqlite3.connect

    def counting(database, *args, **kwargs):
        if str(database) == str(local_db):
            scope = sqlite_scope._SQLITE_ACTIVE_SCOPE.get()
            opened.append(scope is not None and sqlite_scope._scope_owned(scope))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting)
    calls = 2 if caller_scope else 1
    with sqlite_scope.sqlite_connection_scope(True) if caller_scope else nullcontext():
        for index in range(calls):
            records.append(store.log_record(source_type="probe", source_id=f"s3-10g-{index}", title="t", content="c"))
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    assert opened == [True], opened
    assert sqlite_scope._SQLITE_ACTIVE_SCOPE.get() is None
    assert all(store.get_record(record.id) is not None for record in records)
    logged = store.timeline(limit=10, source_type="probe", event_type="local_record_logged")
    assert len(logged) == 1 + calls
