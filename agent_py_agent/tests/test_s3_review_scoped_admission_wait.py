"""S3 复审 D-P1-6：作用域连接新开时的容量准入等待，跟随调用方自己给 SQLite 的忙等上限。

旧实现里 scoped_connection 没有准入等待参数，一律按默认上限（0.5 s）等容量；timeout=0 的非阻塞打开、
25 ms 协作维护切片里的本地存储、blocking=False 的投影读，在容量紧张时都会被拖住最多 0.5 s。

锁定：
- scoped_connection(admission_wait_seconds=0) 容量不足时立即拒绝；不传时照旧有界等待。
- 调用方普查（拦下准入，只看传了多少）：usage 来源投影读写、会话列表非阻塞与分页、本地存储按当前连接时限、
  网关历史账本按调用方的 sqlite_timeout。
"""
from __future__ import annotations

import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import session_list_index
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
from agent_py_agent.agent.conversation.usage_sources import UsageSourceIndex
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.io.sqlite_scope import scoped_connection
from agent_py_agent.agent.local_storage.schema import _LOCAL_CONNECTION_TIMEOUT
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

_WAIT = 0.4


@pytest.fixture
def one_per_database(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", _WAIT)


@pytest.mark.parametrize(("wait", "bounded"), [(0.0, False), (None, True)])
def test_scoped_connection_admission_wait_follows_the_caller(tmp_path, one_per_database, wait, bounded):
    path = tmp_path / "full.sqlite"
    holder = sqlite_pool.reserve_sqlite_connection(path, fds=0)
    try:
        started = time.monotonic()
        with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_connection_capacity_database"):
            with scoped_connection(path, False, lambda: sqlite3.connect(path), admission_wait_seconds=wait):
                pass
        elapsed = time.monotonic() - started
    finally:
        holder.release()
    assert (elapsed >= _WAIT * 0.9) if bounded else (elapsed < _WAIT / 2), elapsed


def _spy(monkeypatch):
    seen = []

    def refuse(path, connect, **options):
        seen.append(options.get("admission_wait_seconds"))
        raise RuntimeDatabaseDeferred("sqlite_connection_capacity_database")

    monkeypatch.setattr(sqlite_scope, "guarded_runtime_connect", refuse)
    monkeypatch.setattr(session_list_index, "guarded_runtime_connect", refuse)
    return seen


def _reader(path):
    return {}, None


def _usage_read(tmp_path):
    index = UsageSourceIndex(tmp_path / "model_usage")
    index.path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(index.path).close()
    with index.read_connection():
        pass


def _usage_write(tmp_path):
    with UsageSourceIndex(tmp_path / "model_usage").write_connection():
        pass


def _session_list(tmp_path, **options):
    root = tmp_path / "session_tasks"
    root.mkdir(exist_ok=True)
    with SessionListIndex(root, kind="session_task", reader=_reader)._connection(**options):
        pass


def _local_store(tmp_path):
    token = _LOCAL_CONNECTION_TIMEOUT.set(0.0)  # 构造时就会开连接，先设时限
    try:
        with LocalStore(tmp_path / "local.db")._connection():
            pass
    finally:
        _LOCAL_CONNECTION_TIMEOUT.reset(token)


def _history_ledger(tmp_path, **options):
    root = tmp_path / "ledger-root"
    root.mkdir(exist_ok=True)
    with GatewayHistoryLedger(SimpleNamespace(storage=SimpleNamespace(root=root))).connection(**options):
        pass


@pytest.mark.parametrize(("caller", "expected"), [
    (_usage_read, 0.0),
    (_usage_write, 0.0),
    (lambda tmp_path: _session_list(tmp_path, blocking=False), 0.0),
    (lambda tmp_path: _session_list(tmp_path, projection_page=True), 0.0),
    (lambda tmp_path: _session_list(tmp_path), None),
    (_local_store, 0.0),
    (lambda tmp_path: _history_ledger(tmp_path, sqlite_timeout=0.0), 0.0),
    (lambda tmp_path: _history_ledger(tmp_path), 5.0),
], ids=["usage_read", "usage_write", "session_list_nonblocking", "session_list_page", "session_list_blocking",
        "local_store_timeout_0", "history_ledger_timeout_0", "history_ledger_default"])
def test_callers_pass_their_own_admission_wait(tmp_path, monkeypatch, caller, expected):
    seen = _spy(monkeypatch)
    with pytest.raises(RuntimeDatabaseDeferred):
        caller(tmp_path)
    assert seen and seen[0] == expected, seen
