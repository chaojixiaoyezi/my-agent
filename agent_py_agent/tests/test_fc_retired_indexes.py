"""别的索引已经管得到的索引不再留着：每问一句都要多写它们。老库照常打开，空闲车道再一条一条换掉，查法不变。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from itertools import combinations

import pytest

from agent_py_agent.agent.io.sqlite_schema import _SQLITE_SCHEMA_FINGERPRINT_KEY
from agent_py_agent.agent.runtime_db.current_obligations import has_parent, open_attempt, rare_event
from agent_py_agent.agent.runtime_db.operation_index_maintenance import (
    install_operation_created_index,
)
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import _RETIRED_INDEX_NAMES, runtime_db_path
from agent_py_agent.agent.user_space import kept_files

OLD = {
    "idx_llm_records_owner_task": "llm_call_records(owner_id, task_id, created_at DESC)",
    "idx_llm_records_owner_model": "llm_call_records(owner_id, model, created_at DESC)",
    "idx_agent_attempts_run": "agent_attempts(agent_run_id)",
    "idx_agent_attempts_stale_time": "agent_attempts(started_at, agent_run_id, attempt_id) "
                                     "WHERE status IN ('running','created','unknown')",
    "idx_agent_attempts_status_ended": "agent_attempts(status, ended_at)",
    "idx_agent_runs_active_tree": "agent_runs(task_run_id, current_attempt_id) WHERE status IN ('', 'created')",
    "idx_agent_runs_current_attempt": "agent_runs(current_attempt_id)",
    "idx_agent_runs_parent": "agent_runs(parent_agent_run_id)",
    "idx_agent_runs_parent_task_status": "agent_runs(parent_agent_run_id, task_run_id, status, agent_run_id)",
    "idx_runtime_events_type": "runtime_events(event_type, created_at)",
    "idx_runtime_events_type_identity": "runtime_events(event_type, agent_run_id, attempt_id, seq)",
    "idx_runtime_events_type_seq": "runtime_events(event_type, seq)",
    "idx_task_runs_closed_at": "task_runs(closed_at)",
    "idx_telemetry_task_owner": "telemetry_task_calls(owner_id)",
    "idx_telemetry_task_status": "telemetry_task_calls(status, started_at, task_id)",
    "idx_telemetry_task_trigger": "telemetry_task_calls(trigger_kind, started_at, task_id)",
    "idx_tool_operations_run": "tool_operations(agent_run_id)",
    "idx_llm_records_task_keyset": "llm_call_records(owner_id, task_id, created_at DESC, record_id DESC)",
    "idx_llm_records_model_keyset": "llm_call_records(owner_id, model, created_at DESC, record_id DESC)",
    # 按旧账本的筛选组合独立重建，确保迁移既不漏删也不误删。
    **{
        "idx_llm_records_filter_" + "_".join(fields):
            "llm_call_records(owner_id, " + ", ".join(fields) + ", created_at DESC, record_id DESC)"
        for width in range(1, 5)
        for fields in combinations(("task_id", "role", "model", "status"), width)
        if fields not in {("task_id",), ("model",)}
    },
}
LOOKUPS = {
    "agent_attempts WHERE agent_run_id=?": "sqlite_autoindex_agent_attempts_2",
    f"agent_attempts WHERE {open_attempt()} AND status IN ('created', ?, 'running')": "idx_agent_attempts_open_time",
    f"agent_attempts WHERE {open_attempt()} AND (started_at, agent_run_id) > (?,?) ORDER BY started_at, agent_run_id":
        "idx_agent_attempts_open_time",
    f"agent_runs WHERE parent_agent_run_id=? AND {has_parent()} AND status IN ('created','running','unknown','')": "idx_agent_runs_child_of",
    f"runtime_events WHERE event_type=? AND {rare_event()} ORDER BY seq LIMIT 50": "idx_runtime_events_rare_type",
    f"runtime_events WHERE event_type=? AND {rare_event()} AND agent_run_id=? AND attempt_id=? AND seq>?":
        "idx_runtime_events_rare_type",
    "runtime_events WHERE event_type='agent_run.completed' AND agent_run_id=?": "idx_runtime_events_agent_run_seq",
    "task_runs WHERE closed_at=0 ORDER BY created_at, task_run_id LIMIT 50": "idx_task_runs_open_page",
    "telemetry_task_calls WHERE status=? ORDER BY started_at, task_id LIMIT 50": "idx_telemetry_task_order",
    "tool_operations WHERE agent_run_id=?": "idx_tool_operations_run_status",
}


@pytest.fixture
def database(tmp_path):
    home = tmp_path / "owners" / "local" / "main"
    home.mkdir(parents=True)
    RuntimeRepository(runtime_db_path(home)).upsert_wake(root_task_id="task-1", next_due_at=1.0)
    kept_files.close_connections(home)
    return runtime_db_path(home)


def _indexes(database):
    with closing(sqlite3.connect(database)) as db:
        return {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}


# 函数用途: 把新库改回旧版留下的样子：旧索引都在，新的“少见事件”索引和前台待办表都还没有。
def _made_old(database):
    kept = _indexes(database)
    with closing(sqlite3.connect(database)) as db, db:
        for name, columns in OLD.items():
            db.execute(f"CREATE INDEX {name} ON {columns}")
        db.execute("DROP INDEX idx_runtime_events_rare_type")
        for name, in db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'sync_foreground%'").fetchall():
            db.execute(f"DROP TRIGGER {name}")
        db.execute("DROP TABLE pending_foreground_recoveries")
        db.execute("INSERT INTO runtime_events(event_id, event_type, task_run_id, agent_run_id, attempt_id, payload_json, created_at) "
                   "VALUES ('e1', 'attempt_recovered', 'task', 'run', 'waiting', '{\"operator\":\"foreground-user-turn\"}', 1)")
        assert db.execute("UPDATE metadata SET value='older' WHERE key=?", (_SQLITE_SCHEMA_FINGERPRINT_KEY,)).rowcount == 1
    return kept


def test_opening_an_old_database_leaves_the_big_index_work_for_later(database):
    assert set(OLD) == set(_RETIRED_INDEX_NAMES)
    kept = _made_old(database)
    assert not kept & set(OLD)
    RuntimeRepository(database).upsert_wake(root_task_id="task-2", next_due_at=2.0)
    assert _indexes(database) == kept - {"idx_runtime_events_rare_type"} | set(OLD)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT root_task_id FROM wake_queue ORDER BY 1").fetchall() == [("task-1",), ("task-2",)]
        assert db.execute("SELECT attempt_id FROM pending_foreground_recoveries").fetchall() == [("waiting",)]
        for lookup in LOOKUPS:
            plan = [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN SELECT * FROM {lookup}", ("",) * lookup.count("?"))]
            assert "SCAN" not in plan[0], plan


def test_the_idle_lane_swaps_them_and_nothing_else(database):
    kept = _made_old(database)
    RuntimeRepository(database)
    assert install_operation_created_index(database, budget_ms=10000) == "installed"
    assert _indexes(database) == kept
    assert install_operation_created_index(database, budget_ms=10000) == "already_present"
    RuntimeRepository(database).upsert_wake(root_task_id="task-2", next_due_at=2.0)
    assert _indexes(database) == kept


def test_somebody_speaking_stops_the_swap_between_two_and_the_rest_comes_later(database):
    kept = _made_old(database)
    RuntimeRepository(database)
    seen = []

    # 函数用途: 等到删掉三条旧索引以后有人开口。
    def quiet():
        seen.append(len(_indexes(database) & set(OLD)))
        return seen[-1] > len(OLD) - 3

    with pytest.raises(RuntimeDatabaseDeferred, match="index_foreground_active") as stopped:
        install_operation_created_index(database, budget_ms=10000, is_idle=quiet)
    assert stopped.value.effect_outcome == "partial"
    left = _indexes(database)
    assert "idx_runtime_events_rare_type" in left and len(left & set(OLD)) == len(OLD) - 3
    assert install_operation_created_index(database, budget_ms=10000) == "installed"
    assert _indexes(database) == kept


@pytest.mark.parametrize("lookup", LOOKUPS)
def test_the_same_rows_are_still_found_by_an_index(database, lookup):
    with closing(sqlite3.connect(database)) as db:
        plan = [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN SELECT * FROM {lookup}", ("",) * lookup.count("?"))]
    assert LOOKUPS[lookup] in plan[0], plan
