"""工具时间窗的真实仓储读口、升级事务和冲突行为。"""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.runtime_db import (
    operation_index_contract,
    operation_index_maintenance,
    schema,
)
from agent_py_agent.agent.runtime_db.current_obligations import _RUN_OPEN
from agent_py_agent.agent.runtime_db.operation_index_maintenance import (
    advance_owner_operation_created_index,
    install_operation_created_index,
    main,
)
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.defaults import default_config_int
from agent_py_agent.agent.settings.parameter_registry import parameter_registry


def test_created_page_uses_covering_index_for_range_and_ties(tmp_path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    with repo.transaction() as conn:
        conn.executemany(
            "INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id, attempt_generation, "
            "tool_operation_generation, operation_type, created_at, updated_at) "
            "VALUES (?, 'run', 'attempt', 1, 1, 'test', ?, 10)",
            [("before", 9), ("b", 10), ("a", 10), ("c", 11), ("end", 12)],
        )

    statements = []
    read = repo._runtime_connect

    def trace_connection():
        conn = read()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(repo, "_runtime_connect", trace_connection)
    first = repo.operations_created_page(start=10, end=12, limit=1)
    assert [tuple(row) for row in first] == [("a", 10)]
    next_page = repo.operations_created_page(start=10, end=12, limit=3, after=(10, "a"))
    assert [tuple(row) for row in next_page] == [("b", 10), ("c", 11)]
    queries = [statement for statement in statements if statement.startswith("SELECT operation_id, created_at")]
    assert len(queries) == 2
    with closing(sqlite3.connect(repo.db_path)) as conn:
        bounds = ("created_at>?", "(created_at,operation_id)>(?,?)")
        index = operation_index_contract.TOOL_OPERATION_CREATED_INDEX
        for query, lower in zip(queries, bounds, strict=True):
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query)]
            assert any(f"SEARCH tool_operations USING COVERING INDEX {index}" in detail
                       and lower in detail and "created_at<?" in detail for detail in plan), plan
            assert not any("TEMP B-TREE" in detail or "SCAN tool_operations" in detail for detail in plan), plan


def test_online_upgrade_defers_busy_writer_and_preserves_live_read_snapshot(tmp_path):
    path = tmp_path / "runtime.db"
    repo = RuntimeRepository(path)
    task = repo.create_task(owner_id="owner", title="原权威记录")
    with repo.transaction() as conn:
        conn.execute(f"DROP INDEX {operation_index_contract.TOOL_OPERATION_CREATED_INDEX}")
        conn.execute("UPDATE metadata SET value='pre-time-index' WHERE key='sqlite_schema_fingerprint'")
    # 正常打开既有库不抢写锁去扫描历史。
    repo = RuntimeRepository(path)
    with pytest.raises(RuntimeDatabaseDeferred, match="tool_operation_created_index_missing"):
        repo.operations_created_page(start=0, end=1, limit=1)

    with closing(sqlite3.connect(path, timeout=0)) as reader, closing(sqlite3.connect(path, timeout=0)) as writer:
        reader.execute("BEGIN")
        assert not operation_index_contract.tool_operation_created_index_present(reader)
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_write_busy"):
            install_operation_created_index(path, budget_ms=1000)
        writer.rollback()
        assert not operation_index_contract.tool_operation_created_index_present(writer)
        assert install_operation_created_index(path, budget_ms=1000) == "installed"
        assert not operation_index_contract.tool_operation_created_index_present(reader)
        assert operation_index_contract.tool_operation_created_index_present(writer)
        reader.rollback()

    assert install_operation_created_index(path, budget_ms=1000) == "already_present"
    assert repo.get_task(task["task_id"])["title"] == "原权威记录"


@pytest.mark.parametrize("table, column", [("tool_operations", "settled_at"), ("tasks", "created_at")])
def test_same_name_wrong_index_is_not_replaced(tmp_path, table, column):
    path = tmp_path / "runtime.db"
    repo = RuntimeRepository(path)
    name = operation_index_contract.TOOL_OPERATION_CREATED_INDEX
    with repo.transaction() as conn:
        conn.execute(f"DROP INDEX {name}")
        conn.execute(f"CREATE INDEX {name} ON {table}({column})")
    with pytest.raises(ValueError, match="同名对象"):
        install_operation_created_index(path, budget_ms=1000)
    with pytest.raises(ValueError, match="同名对象"):
        repo.operations_created_page(start=0, end=1, limit=1)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT tbl_name, sql FROM sqlite_schema WHERE name=?", (name,)).fetchone() == (
            table, f"CREATE INDEX {name} ON {table}({column})",
        )


def test_online_upgrade_refuses_to_switch_journal_mode(tmp_path):
    path = tmp_path / "runtime.db"
    repo = RuntimeRepository(path)
    with repo.transaction() as conn:
        conn.execute(f"DROP INDEX {operation_index_contract.TOOL_OPERATION_CREATED_INDEX}")
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        with pytest.raises(RuntimeDatabaseDeferred, match="index_requires_wal"):
            install_operation_created_index(path, budget_ms=1000)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert not operation_index_contract.tool_operation_created_index_present(conn)


def test_operator_created_window_resumes_without_writes(tmp_path, capsys):
    path = tmp_path / "runtime.db"
    repo = RuntimeRepository(path)
    with repo.transaction() as conn:
        conn.executemany(
            "INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id, attempt_generation, "
            "tool_operation_generation, operation_type, created_at, updated_at) "
            "VALUES (?, 'run', 'attempt', 1, 1, 'test', 10, 10)",
            [("b",), ("a",)],
        )
    args = ["--db", str(path), "--created-at-window", "10", "11", "--limit", "1"]
    assert main(args) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["items"] == [{"operation_id": "a", "created_at": 10.0}]
    assert main([*args, "--after", *map(str, response["next_cursor"])]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["items"] == [{"operation_id": "b", "created_at": 10.0}]
    assert response["next_cursor"] is None

    with repo.transaction() as conn:
        conn.execute(f"DROP INDEX {operation_index_contract.TOOL_OPERATION_CREATED_INDEX}")
    assert main(args) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["reason"] == "tool_operation_created_index_missing"
    assert error["effect_outcome"] == "not_started"
    assert "--created-at-budget-ms" in error["next_action"]


@pytest.mark.parametrize("older_catalog", [True, False], ids=["1117-catalog", "1203-catalog"])
def test_existing_runtime_opens_without_active_tree_index_build(tmp_path, monkeypatch, older_catalog):
    path = tmp_path / "runtime.db"
    base_sql = schema._BASE_RUNTIME_SQL
    if older_catalog:
        # 1117 已有 current-run partial 索引，尚无 thread_stop_fences 和 active-tree 索引。
        with monkeypatch.context() as legacy:
            legacy.setattr(schema, "_BASE_RUNTIME_SQL", tuple(
                stmt for stmt in base_sql
                if not any(name in stmt for name in ("thread_stop_fences", "idx_agent_runs_active_tree"))
            ))
            RuntimeRepository(path)
    else:
        RuntimeRepository(path)

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(f"DROP INDEX IF EXISTS {operation_index_contract.TOOL_OPERATION_CREATED_INDEX}")
        conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,created_at,updated_at) "
                     "VALUES ('historical','legacy','done',1,1), ('unclosed','legacy','',1,1)")
        before = conn.execute(
            "SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'"
        ).fetchone()[0]
    observed = []
    connect = RuntimeRepository._runtime_connect

    def trace_connection(self):
        conn = connect(self)
        conn.set_trace_callback(observed.append)
        return conn

    monkeypatch.setattr(RuntimeRepository, "_runtime_connect", trace_connection)
    RuntimeRepository(path)
    assert not any("CREATE INDEX" in stmt and "idx_agent_runs_active_tree" in stmt for stmt in observed)
    with closing(sqlite3.connect(path)) as conn:
        current_fingerprint = conn.execute(
            "SELECT value FROM metadata WHERE key='sqlite_schema_fingerprint'"
        ).fetchone()[0]
        assert (current_fingerprint != before) is older_catalog
        names = {row[1] for row in conn.execute("PRAGMA index_list(agent_runs)")}
        assert ("idx_agent_runs_active_tree" in names) is not older_catalog
        assert conn.execute("SELECT 1 FROM sqlite_schema WHERE name='thread_stop_fences'").fetchone()
        active_query = (
            "SELECT agent_run_id FROM agent_runs INDEXED BY idx_agent_runs_current_run "
            f"WHERE {_RUN_OPEN} AND status IN ('', 'created')"
        )
        explain = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + active_query)]
        assert any("USING INDEX idx_agent_runs_current_run" in line for line in explain), explain
        assert conn.execute(active_query).fetchall() == [("unclosed",)]


@pytest.mark.parametrize("stop_reason", ["index_foreground_active", "index_budget_exhausted", "index_idle_probe_failed"])
def test_owner_index_automation_yields_during_ddl_and_retries_atomically(tmp_path, monkeypatch, stop_reason):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    with repo.transaction() as conn:
        conn.execute(f"DROP INDEX {operation_index_contract.TOOL_OPERATION_CREATED_INDEX}")
        # 让 CREATE INDEX 确实跑过 SQLite 进度回调；这是取消行为单测，并非容量验收。
        conn.executemany(
            "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
            "tool_operation_generation,operation_type,created_at,updated_at) VALUES(?,'run','attempt',1,1,'test',1,1)",
            [(str(i),) for i in range(2000)],
        )

    checks = 0

    def idle_until_sqlite_progress():
        nonlocal checks
        checks += 1
        if checks < 5:
            return True
        if stop_reason == "index_idle_probe_failed":
            raise RuntimeError("模拟活动探测失败")
        return stop_reason != "index_foreground_active"

    if stop_reason == "index_budget_exhausted":
        # 开始、预检与进入 DDL 用同一时间；SQLite 首次进度回调时截止。
        times = iter([0.0] * 5)
        monkeypatch.setattr(operation_index_maintenance, "time",
                            SimpleNamespace(monotonic=lambda: next(times, 10000.0)))

    config = AgentConfig()
    deferred = advance_owner_operation_created_index(tmp_path, config, is_idle=idle_until_sqlite_progress)
    assert deferred["status"] == "deferred" and deferred["reason"] == stop_reason
    assert deferred["effect_outcome"] == "not_started" and checks == 5
    with closing(sqlite3.connect(repo.db_path)) as conn:
        assert not operation_index_contract.tool_operation_created_index_present(conn)
        assert conn.execute("SELECT COUNT(*) FROM tool_operations").fetchone()[0] == 2000

    installed = advance_owner_operation_created_index(tmp_path, config, is_idle=lambda: True)
    assert installed["status"] == "installed" and installed["effect_outcome"] == "committed"
    with closing(sqlite3.connect(repo.db_path)) as conn:
        assert operation_index_contract.tool_operation_created_index_present(conn)
        conn.execute("BEGIN IMMEDIATE")
        # 已发布时只读 catalog，即使有人占 SQLite 写锁也不请求写入。
        present = advance_owner_operation_created_index(tmp_path, config, is_idle=lambda: True)
        assert present["status"] == "already_present" and present["effect_outcome"] == "not_started"


def test_owner_index_automation_respects_registered_budget_and_existing_only(tmp_path):
    key = "runtime_db_operation_index_budget_ms"
    config = AgentConfig()
    spec = parameter_registry()[key]
    assert spec.default == default_config_int(key) == config.runtime_db_operation_index_budget_ms
    assert spec.category == "存储维护" and spec.tier == "deployment"
    shadow = parameter_registry()["local_store_shadow_rebuild_budget_seconds"]
    assert shadow.default == config.local_store_shadow_rebuild_budget_seconds == 900.0
    assert shadow.category == "存储维护" and shadow.tier == "deployment"
    with pytest.raises(ValueError, match="runtime_db_operation_index_budget_ms"):
        AgentConfig(runtime_db_operation_index_budget_ms=300001)
    for invalid_shadow in (True, float("nan"), float("inf"), 3600.1):
        with pytest.raises(ValueError, match="local_store_shadow_rebuild_budget_seconds"):
            AgentConfig(local_store_shadow_rebuild_budget_seconds=invalid_shadow)
    owner = tmp_path / "not-present"
    disabled = advance_owner_operation_created_index(
        owner, AgentConfig(runtime_db_operation_index_budget_ms=0), is_idle=lambda: pytest.fail("disabled idle probe"),
    )
    assert disabled["status"] == "disabled"
    foreground = advance_owner_operation_created_index(owner, config, is_idle=lambda: False)
    assert foreground["reason"] == "index_foreground_active"
    missing = advance_owner_operation_created_index(owner, config, is_idle=lambda: True)
    assert missing["status"] == "missing" and not owner.exists()


def _cold_rollback_runtime(tmp_path):
    path = tmp_path / "runtime.db"
    repo = RuntimeRepository(path)
    with repo.transaction() as conn:
        conn.execute(f"DROP INDEX {operation_index_contract.TOOL_OPERATION_CREATED_INDEX}")
        conn.execute(
            "INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
            "tool_operation_generation,operation_type,created_at,updated_at)"
            " VALUES('old-operation','run','attempt',1,1,'test',5,5)"
        )
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    return path


def test_cold_rollback_runtime_automation_enters_wal_after_native_reader_drains(tmp_path):
    path = _cold_rollback_runtime(tmp_path)
    original = path.stat().st_ino
    config = AgentConfig()
    with closing(sqlite3.connect(path)) as reader:
        reader.execute("BEGIN")
        before = reader.execute("SELECT * FROM tool_operations").fetchall()
        busy = advance_owner_operation_created_index(tmp_path, config, is_idle=lambda: True)
        assert (busy["status"], busy["reason"], busy["effect_outcome"]) == (
            "deferred", "sqlite_write_busy", "not_started",
        ), busy
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert reader.execute("SELECT * FROM tool_operations").fetchall() == before

    installed = advance_owner_operation_created_index(tmp_path, config, is_idle=lambda: True)
    assert (installed["status"], installed["effect_outcome"], installed["wal_prepared"]) == (
        "installed", "committed", True,
    ), installed
    assert path.stat().st_ino == original
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("SELECT * FROM tool_operations").fetchall() == before
        assert operation_index_contract.tool_operation_created_index_present(conn)


def test_cold_rollback_runtime_automation_keeps_wal_fact_if_index_is_preempted(tmp_path, monkeypatch):
    path = _cold_rollback_runtime(tmp_path)
    real_prepare = operation_index_maintenance._prepare_runtime_wal
    idle = True

    def prepare_then_foreground(*args, **kwargs):
        nonlocal idle
        result = real_prepare(*args, **kwargs)
        idle = False
        return result

    monkeypatch.setattr(operation_index_maintenance, "_prepare_runtime_wal", prepare_then_foreground)
    deferred = advance_owner_operation_created_index(tmp_path, AgentConfig(), is_idle=lambda: idle)
    assert (deferred["status"], deferred["reason"], deferred["effect_outcome"], deferred["wal_prepared"]) == (
        "deferred", "index_foreground_active", "partial", True,
    ), deferred
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert not operation_index_contract.tool_operation_created_index_present(conn)
    installed = advance_owner_operation_created_index(tmp_path, AgentConfig(), is_idle=lambda: True)
    assert installed["status"] == "installed" and installed["effect_outcome"] == "committed"


def test_cold_rollback_runtime_automation_leaves_existing_journal_to_recovery(tmp_path):
    path = _cold_rollback_runtime(tmp_path)
    journal = path.with_name(path.name + "-journal")
    journal.write_bytes(b"retained rollback journal")
    receipt = advance_owner_operation_created_index(tmp_path, AgentConfig(), is_idle=lambda: True)
    assert (receipt["status"], receipt["reason"], receipt["effect_outcome"]) == (
        "deferred", "index_wal_sidecars_present", "not_started",
    ), receipt
    assert journal.read_bytes() == b"retained rollback journal"
    with path.open("rb") as db:
        assert db.read(20)[18:20] == b"\x01\x01"
