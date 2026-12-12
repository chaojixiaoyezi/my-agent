"""用真实调用捕获 Q1–Q5 的 SQL，守护热查询索引与存量库自动补建。"""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage.tool_operations import (
    ToolOperationClaimRequest,
    new_tool_operation_holder,
)
from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import (
    RuntimeRepository,
    _uncertain_attempt_mutation_ids,
)

_GROWING_TABLES = (
    "runtime_events", "tool_operations", "resource_mutations",
    "agent_attempts", "agent_runs", "task_runs",
)
_NEW_INDEXES = {
    "idx_resource_mutations_attempt": ("resource_mutations", ("attempt_id", "state")),
    "idx_tool_operations_run_status": ("tool_operations", ("agent_run_id", "status")),
}
_HOT_QUERIES = (
    ("Q1-all-events", "SEARCH runtime_events USING INDEX idx_runtime_events_agent_run_seq"),
    ("Q1-event-type", "SEARCH runtime_events USING INDEX idx_runtime_events_agent_run_seq"),
    ("Q2-event-bounds", "SEARCH runtime_events"),
    ("Q3-supersede", "SEARCH resource_mutations USING INDEX idx_resource_mutations_attempt"),
    ("Q3-terminal", "SEARCH resource_mutations USING INDEX idx_resource_mutations_attempt"),
    ("Q4-uncertain", "SEARCH resource_mutations USING INDEX idx_resource_mutations_attempt"),
    ("Q5-claim", "idx_tool_operations_run_status (agent_run_id=? AND status=?)"),
)


def _require(condition, reason):
    if not condition:
        pytest.skip(reason)








def test_schema_fingerprint_installs_both_indexes_on_upgrade(tmp_path, monkeypatch):
    path = tmp_path / "runtime.db"
    legacy = tuple(sql for sql in schema._BASE_RUNTIME_SQL if not any(name in sql for name in _NEW_INDEXES))
    assert len(legacy) == len(schema._BASE_RUNTIME_SQL) - len(_NEW_INDEXES)
    with monkeypatch.context() as patch:
        patch.setattr(schema, "_BASE_RUNTIME_SQL", legacy)
        old_repo = RuntimeRepository(path)
        survivor = old_repo.create_task(owner_id="plan-owner", title="升级保留")
    with sqlite3.connect(path) as conn:
        assert not conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name IN (?, ?)", tuple(_NEW_INDEXES),
        ).fetchall()
        old_fingerprint = conn.execute("SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'").fetchone()[0]

    repo = RuntimeRepository(path)
    assert repo.get_task(survivor["task_id"])["title"] == "升级保留"
    with sqlite3.connect(path) as conn:
        for name, (table, columns) in _NEW_INDEXES.items():
            assert name in {row[1] for row in conn.execute(f"PRAGMA index_list({table})")}
            assert tuple(row[2] for row in conn.execute(f"PRAGMA index_info({name})")) == columns
        assert conn.execute("SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'").fetchone()[0] != old_fingerprint
        assert repo._install_runtime_schema(conn) is False
