"""离线索引维护 CLI 拒绝比宿主更新的运行库。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from agent_py_agent.agent.common.nofollow_fs import _supports_dir_fd
from agent_py_agent.agent.runtime_db.schema import RUNTIME_DB_FILENAME


@pytest.mark.skipif(not _supports_dir_fd(), reason="离线维护需要 no-follow 目录 FD")
def test_offline_maintenance_cli_refuses_future_schema_without_mutation(tmp_path):
    database = tmp_path.resolve() / RUNTIME_DB_FILENAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript("""
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO metadata VALUES ('schema_generation', '999');
            CREATE TABLE tool_operations (
                operation_id TEXT PRIMARY KEY,
                agent_run_id TEXT,
                operation_type TEXT,
                outcome_json TEXT,
                created_at REAL,
                status TEXT,
                future_value TEXT
            );
            INSERT INTO tool_operations VALUES
                ('op', 'run', 'fixture', '{}', 0, 'UNKNOWN', 'preserve');
        """)
    before = database.read_bytes()

    result = subprocess.run(
        [sys.executable, "-m", "agent_py_agent.agent.runtime_db.operation_index_maintenance",
         "--db", str(database)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 2, result.stderr
    assert not result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "failed"
    assert payload["error_code"] == payload["reason"] == "STORE_SCHEMA_NEWER"
    assert payload["effect_outcome"] == "not_started"
    assert payload["next_action"] == "使用支持该数据库代际的版本重新执行维护。"
    assert database.read_bytes() == before
