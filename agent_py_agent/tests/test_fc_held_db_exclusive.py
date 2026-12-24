"""经各业务入口验证异线程空闲读连接能交还代次门，只测互斥与关闭证明。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts.recovery_pending_index import settle_projection_conflict
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed
from agent_py_agent.agent.io.sqlite_recovery import recover_sqlite_database
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.operation_index_maintenance import install_operation_index
from agent_py_agent.agent.runtime_db.recovery_guard import (
    request_runtime_db_recovery,
    runtime_db_generation_guard,
    runtime_db_recovery_pending,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.rollback_tool_results import prepare_runtime_db_rollback
from agent_py_agent.cli.prepare_runtime_db_rollback import (
    _probe_channel_projection_locks,
    _restore_projection_journal,
)
from agent_py_agent.tests.support.sqlite_cache import isolated_sqlite_cache as isolated_sqlite_cache

pytestmark = [pytest.mark.skipif(os.name != "posix", reason="POSIX 只读停放"),
              pytest.mark.usefixtures("isolated_sqlite_cache")]


def _consume_conflict(path):
    request_runtime_db_recovery(path, reason="connection_generation_conflict")
    settle_projection_conflict(path)
    assert not path.exists()
    assert len(list(path.parent.glob(path.name + ".damaged-*"))) == 1


def _recover(path):
    assert recover_sqlite_database(path)["status"] == "healthy"


def _restore_journal(path):
    checkpoints = []
    assert _restore_projection_journal(path, lambda: checkpoints.append(True))
    assert checkpoints == [True]


def _install_index(path):
    assert install_operation_index(path) in {"installed", "already_present"}


def _preview_rollback(path):
    report = prepare_runtime_db_rollback(path.parent)
    # 没有待降级的外置引用时，预检直接报告 ready。
    assert report["state"] == "ready", report
    assert report["effect_outcome"] == "not_started"


@pytest.mark.parametrize("owner", ["local/main", "feishu/scoped"])
@pytest.mark.parametrize("operation", [
    _consume_conflict, _recover, _restore_journal, _probe_channel_projection_locks, _install_index, _preview_rollback,
])
def test_exclusive_entry_retires_foreign_idle_reader(tmp_path, owner, operation):
    root = tmp_path / owner
    root.mkdir(mode=0o700, parents=True)
    if operation in {_install_index, _preview_rollback}:
        path = root / "runtime.db"
        RuntimeRepository(path)
    else:
        path = root / "projection.sqlite3"
        with runtime_db_generation_guard(path), closing(sqlite3.connect(path)) as db:
            if operation is _restore_journal:
                assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            db.execute("PRAGMA user_version=1")
    with sqlite_connection_scope(True), ThreadPoolExecutor(1) as pool:
        with readonly_sqlite_connection(path) as lease:
            assert lease.execute("PRAGMA user_version").fetchone() is not None
        assert not physical_sqlite_close_confirmed(lease._target)
        pool.submit(operation, path).result()
        assert physical_sqlite_close_confirmed(lease._target)
        assert not runtime_db_recovery_pending(path)
