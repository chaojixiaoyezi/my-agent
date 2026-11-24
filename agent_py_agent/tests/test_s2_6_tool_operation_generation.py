"""S2-6 前置：工具操作代数由 attempt_tool_generations 的持久高水位单调分配，不再用 COUNT(*)+1。

锁定：
- 正常创建仍是 1、2、3……，与原口径一致。
- 删掉同一 attempt 下的行之后，新建操作的代数不复用。
- 旧版本写入、未计入高水位的行也被计入；attempt 行缺失也照常分配。
- 存量库打开时补建高水位表，既有表结构不变。
"""
from __future__ import annotations

import sqlite3

from agent_py_agent.agent.io.sqlite_schema import stamp_schema
from agent_py_agent.agent.runtime_db.operations import next_tool_operation_generation
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


def _generations(repo, attempt_id):
    return [int(row["tool_operation_generation"]) for row in repo.operations_for_attempt(attempt_id)]


def test_generations_stay_sequential_and_are_never_reused_after_deletion(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    run = repo.record_run_creation(owner_id="local/main", run_id="first", goal="执行")
    created = [repo.create_tool_operation(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"],
                                          operation_type="run_command") for _ in range(3)]
    assert _generations(repo, run["attempt_id"]) == [1, 2, 3]
    with repo._runtime_connection() as conn:
        conn.execute("DELETE FROM tool_operations WHERE operation_id IN (?, ?)",
                     (created[1]["operation_id"], created[2]["operation_id"]))
        conn.commit()
    again = repo.create_tool_operation(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"],
                                       operation_type="run_command")
    assert int(again["tool_operation_generation"]) == 4
    assert _generations(repo, run["attempt_id"]) == [1, 4]


def test_rows_written_without_the_counter_are_still_counted(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    run = repo.record_run_creation(owner_id="local/main", run_id="first", goal="执行")
    conn = sqlite3.connect(repo.db_path)
    try:
        # 模拟旧版本：按 COUNT+1 直接写入两行，不推进高水位。
        for generation in (1, 2):
            conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                         "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,"
                         "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (f"legacy-{generation}", run["agent_run_id"], run["attempt_id"], 1, generation,
                          "run_command", "SUCCEEDED", 2, "{}", 1, 2))
        conn.commit()
        assert next_tool_operation_generation(conn, run["attempt_id"]) == 3
        assert next_tool_operation_generation(conn, run["attempt_id"]) == 4
        # 高水位之后再删行，代数仍从高水位之后分配。
        conn.execute("DELETE FROM tool_operations WHERE attempt_id = ?", (run["attempt_id"],))
        assert next_tool_operation_generation(conn, run["attempt_id"]) == 5
        # attempt 行缺失也照常分配。
        assert next_tool_operation_generation(conn, "missing-attempt") == 1
    finally:
        conn.close()


def test_existing_databases_get_the_table_without_touching_other_tables(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    run = repo.record_run_creation(owner_id="local/main", run_id="first", goal="执行")
    for _ in range(2):
        repo.create_tool_operation(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"],
                                   operation_type="run_command")
    conn = sqlite3.connect(repo.db_path)
    try:
        # 模拟本次之前的库：没有高水位表，结构戳是旧的。
        conn.execute("DROP TABLE attempt_tool_generations")
        stamp_schema(conn, "pre-s2-6")
        conn.commit()
        before = {row[0]: row[1:] for row in conn.execute(
            "SELECT name, rootpage, sql FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    reopened = RuntimeRepository(repo.db_path)
    with reopened._runtime_connection() as conn:
        tables = {row[0]: tuple(row[1:]) for row in conn.execute(
            "SELECT name, rootpage, sql FROM sqlite_master WHERE type='table'")}
    assert "attempt_tool_generations" in tables
    assert all(tables[name] == tuple(value) for name, value in before.items())
    third = reopened.create_tool_operation(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"],
                                           operation_type="run_command")
    assert int(third["tool_operation_generation"]) == 3
