"""旧库上的读事务不应让可选的 WAL 切换耗尽业务等待预算。"""

import sqlite3
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.io.sqlite_pool import sqlite_capacity_class
from agent_py_agent.agent.io.sqlite_scope import current_connection_scope, sqlite_connection_scope
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage.schema import _LOCAL_CONNECTION_TIMEOUT
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


@pytest.mark.timeout(6)
@pytest.mark.parametrize("owner", [OwnerIdentity.provider_user("feishu", "reader"), OwnerIdentity.local_main()])
def test_local_store_reader_does_not_block_optional_wal_switch(tmp_path, owner):
    home = resolve_owner_home(tmp_path, owner)
    store = LocalStore(home.workspace_dir / "local_store" / "local.db")
    with closing(sqlite3.connect(store.db_path, timeout=0)) as reader:
        assert reader.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        with reader:
            reader.executemany(
                "INSERT INTO events(event_id, event_type, created_at) VALUES (?, 'logged', ?)",
                ((f"event-{i}", i) for i in range(10_000)),
            )
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM events").fetchone()[0] == 10_000

        # 控制车道不缓存连接，和缓存溢出时一样走真实的受保护短连接。
        token = _LOCAL_CONNECTION_TIMEOUT.set(1.5)
        try:
            with sqlite_capacity_class("control"), sqlite_connection_scope(enabled=True):
                started = time.monotonic()
                with store._connection() as conn:
                    assert time.monotonic() - started < 1.0
                    assert id(conn._target) in current_connection_scope().uncached
                    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1500
                    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
                    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 10_000
                assert not current_connection_scope().uncached
        finally:
            _LOCAL_CONNECTION_TIMEOUT.reset(token)
        assert reader.in_transaction

    with store._connection() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
