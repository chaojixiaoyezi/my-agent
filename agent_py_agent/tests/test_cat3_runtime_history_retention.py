"""真实 SQLite 小批保留、恢复游标、预算与事务回滚的运行时回归。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import (
    STORAGE_LANE_SLICE_ENTRIES,
    StorageLaneBudget,
    StorageLaneRequest,
)


@pytest.fixture
def database(tmp_path):
    home = home_paths(tmp_path / "isolated")
    home.owner_home_dir.mkdir(parents=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8")
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    conn = sqlite3.connect(repo.db_path)
    try:
        yield home, repo, conn
    finally:
        conn.close()


def _run(conn, identity="run", *, status="done", task="task", attempt="done"):
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                 (task, "task-" + task, status, 100, 101))
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                 (identity, task, status, 100, 101))
    conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at) "
                 "VALUES(?,?,?,?,?,?)", ("attempt-" + identity, identity, 1, attempt, 100, 101))


def _tool(conn, identity="op", *, run="run", status="SUCCEEDED", settled=200, created=100, updated=201,
          outcome=None):
    outcome = json.dumps({"result": "旧结果" * 200}, ensure_ascii=False) if outcome is None else outcome
    conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                 "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,updated_at) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (identity, run, "attempt-" + run, 1, 1, "test_tool", status, settled, outcome, created, updated))
    return outcome


def _event(conn, identity, *, run="run", task="task", created=100):
    conn.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,created_at) "
                 "VALUES(?,?,?,?,?,?)", (identity, "test.pending", "attempt-" + run if run else "", run, task, created))


def _llm(conn, identity, *, owner="owner", created=100, status="completed"):
    conn.execute("INSERT INTO llm_call_records(record_id,call_id,owner_id,status,started_at,finished_at,created_at) "
                 "VALUES(?,?,?,?,?,?,?)", (identity, identity, owner, status, created - 1, created, created))


def _request(home, *, now=200 * 86400, items=None, deadline=None, cursor=None, legal_hold=False, commit=None):
    return StorageLaneRequest("runtime_history", home, now, cursor or {}, StorageLaneBudget(items, None, deadline),
                              legal_hold, commit is not None, None, commit)


def _finish_physical_retention(request, receipt):
    """逻辑裁剪已完，按正式游标有限推进物理责任；仅接受自然partial，不重试busy或SQL异常。"""
    from agent_py_agent.agent.memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES

    assert receipt["cursor"] == {"tool_operations": 0, "runtime_events": 0, "tool_operations_retire": 0,
                                 "task_trees_retire": 0, "tool_operation_tombstones": 0, "llm_call_records": ""}
    for _ in range(32):
        if receipt["complete"]:
            return receipt
        assert receipt.get("deferred_reason") in {"budget_exhausted", "vacuum_pending"}, receipt
        # 每拍仍由原入口封顶25ms，条数不因测试续作而扩大；只有正规续点跨拍传递。
        receipt = retention.maintain_runtime_history_lane(replace(request, cursor=receipt["cursor"]))
        maximum = request.budget.max_items if request.budget.max_items is not None else RETENTION_SCAN_SLICE_ENTRIES
        assert receipt["items"] <= maximum
        assert receipt["slimmed"] == receipt["deleted_events"] == receipt["deleted_llm_records"] == 0
    pytest.fail(f"物理保留责任在有界续作后仍未完成：{receipt}")


@pytest.fixture(params=[False, True], ids=["natural_budget", "physical_budget_expired"])
def expire_first_vacuum(request, monkeypatch):
    """只过期传给原物理回收的这一片预算；复现逻辑已提交而物理责任尚未完成，不动全局时钟。"""
    armed = [bool(request.param)]
    original = retention._runtime_history_vacuum

    def vacuum(repo, path, lane_request, budget, *, receipt=None):
        if armed[0]:
            armed[0] = False
            budget = replace(budget, deadline=time.monotonic() - 1)
        return original(repo, path, lane_request, budget, receipt=receipt)

    if request.param:
        monkeypatch.setattr(retention, "_runtime_history_vacuum", vacuum)

    def arm():
        armed[0] = bool(request.param)

    return arm


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "CANCELLED"])
def test_tool_slimming_preserves_state_timestamp_and_exact_original_digest(database, status):
    _, _, conn = database
    _run(conn)
    original = _tool(conn, status=status)
    conn.commit()
    receipt = retention.slim_terminal_tool_outcomes_step(conn, cutoff=1000, max_rows=8)
    stored, actual_status, updated = conn.execute(
        "SELECT outcome_json,status,updated_at FROM tool_operations").fetchone()
    raw = original.encode("utf-8")
    assert json.loads(stored) == {"retention": "slimmed", "original_sha256": hashlib.sha256(raw).hexdigest(),
                                 "original_bytes": len(raw)}
    assert (actual_status, updated) == (status, 201)
    assert receipt == {"cursor": 0, "complete": True, "items": 1,
                       "bytes": len(raw) - len(stored.encode("utf-8")), "slimmed": 1}
    second = retention.slim_terminal_tool_outcomes_step(conn, cutoff=1000, max_rows=8)
    assert second["slimmed"] == second["bytes"] == 0
    assert conn.execute("SELECT outcome_json FROM tool_operations").fetchone()[0] == stored


def test_tool_retention_revisits_recently_settled_rows_under_continuous_writes(
    database, record_testsuite_property,
):
    from agent_py_agent.agent.memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES

    _, _, conn = database
    day_seconds = 86400
    days = MemoryRetentionPolicy().tool_output_days_after_terminal
    now = 200 * day_seconds
    cutoff = now - days * day_seconds
    body = json.dumps({"output": "x" * (64 * 1024)})
    _run(conn)
    for number in range(1600):
        _tool(conn, f"old-{number}", created=cutoff - 300, settled=cutoff + 300, outcome=body)
    _tool(conn, "recent", created=now, settled=now + 1, outcome="{}")
    conn.commit()
    initial_rows, initial_bytes = conn.execute(
        "SELECT count(*),sum(length(CAST(outcome_json AS BLOB))) FROM tool_operations "
        "WHERE operation_id LIKE 'old-%'").fetchone()
    inspected = []
    for _ in range(20):
        result = retention.slim_terminal_tool_outcomes_step(
            conn, cutoff=cutoff, max_rows=RETENTION_SCAN_SLICE_ENTRIES)
        inspected.append(result["items"])
        assert result["items"] <= RETENTION_SCAN_SLICE_ENTRIES
        assert result["slimmed"] == 0
        if result["complete"]:
            break
    assert result["complete"]
    first_cursor = result["cursor"]
    for day in range(1, 121):
        _tool(conn, f"tail-{day}", created=now + day * day_seconds,
              settled=now + day * day_seconds + 1, outcome="{}")
        conn.commit()
        result = retention.slim_terminal_tool_outcomes_step(
            conn, cutoff=cutoff + day * day_seconds, max_rows=RETENTION_SCAN_SLICE_ENTRIES)
        inspected.append(result["items"])
        assert result["items"] <= RETENTION_SCAN_SLICE_ENTRIES
        assert result["slimmed"] <= result["items"]
    retained_rows, retained_bytes = conn.execute(
        "SELECT count(*),sum(length(CAST(outcome_json AS BLOB))) FROM tool_operations "
        "WHERE operation_id LIKE 'old-%' "
        "AND json_extract(outcome_json,'$.retention') IS NOT 'slimmed'").fetchone()
    evidence = {"initial_rows": initial_rows, "initial_bytes": initial_bytes,
                "first_cursor": first_cursor, "elapsed_days": 120, "retention_days": days,
                "unreclaimed_rows": retained_rows, "unreclaimed_bytes": retained_bytes or 0,
                "max_inspected": max(inspected), "batch_limit": RETENTION_SCAN_SLICE_ENTRIES}
    record_testsuite_property("runtime_tool_revisit", json.dumps(evidence, sort_keys=True))
    assert retained_rows == 0, evidence
    assert conn.execute("SELECT count(*) FROM tool_operations WHERE status='SUCCEEDED' AND updated_at=201"
                        ).fetchone()[0] == initial_rows + 121


def test_runtime_events_revisit_runs_that_settle_after_first_scan(database, record_testsuite_property):
    _, _, conn = database
    day_seconds = 86400
    now = 300 * day_seconds
    cutoff = now - MemoryRetentionPolicy().audit_days * day_seconds
    _run(conn, status="running", attempt="running")
    _event(conn, "old", created=cutoff - 1)
    _event(conn, "recent", created=now)
    conn.commit()
    first = retention.prune_terminal_runtime_events_step(conn, cutoff=cutoff, max_rows=128)
    assert first["deleted_events"] == 0 and first["items"] <= 128
    conn.execute("UPDATE agent_runs SET status='done' WHERE agent_run_id='run'")
    conn.execute("UPDATE agent_attempts SET status='done' WHERE agent_run_id='run'")
    conn.commit()
    inspected = [first["items"]]
    for day in range(1, 31):
        _event(conn, f"tail-{day}", created=now + day * day_seconds)
        conn.commit()
        result = retention.prune_terminal_runtime_events_step(
            conn, cutoff=cutoff + day * day_seconds, max_rows=128)
        inspected.append(result["items"])
        assert result["items"] <= 128 and result["deleted_events"] <= result["items"]
    retained = conn.execute("SELECT count(*) FROM runtime_events WHERE event_id='old'").fetchone()[0]
    evidence = {"first_cursor": first["cursor"], "eligible_old_event_retained": retained,
                "subsequent_passes": 30, "max_inspected": max(inspected), "batch_limit": 128}
    record_testsuite_property("runtime_event_revisit", json.dumps(evidence, sort_keys=True))
    assert retained == 0, evidence
    assert conn.execute("SELECT count(*) FROM runtime_events").fetchone()[0] == 31
    assert conn.execute("SELECT status,updated_at FROM agent_runs").fetchone() == ("done", 101)


@pytest.mark.parametrize("run_status", sorted(AGENT_RUN_TERMINAL_STATUSES))
def test_each_canonical_terminal_run_can_be_slimmed(database, run_status):
    _, _, conn = database
    _run(conn, status=run_status)
    _tool(conn)
    conn.commit()
    assert retention.slim_terminal_tool_outcomes_step(conn, cutoff=1000, max_rows=8)["slimmed"] == 1


@pytest.mark.parametrize("run_status,options", [
    ("running", {}), ("unknown", {}), ("", {}), ("DONE", {}),
    ("done", {"status": "UNKNOWN"}), ("done", {"status": "EXECUTING"}),
    ("done", {"status": "CLAIMED"}), ("done", {"status": "succeeded"}),
    ("done", {"settled": 0}), ("done", {"settled": 1000}),
    ("done", {"created": 1000}), ("done", {"run": "missing"}),
])
def test_tool_unsettled_unknown_recent_or_unproven_rows_are_untouched(database, run_status, options):
    _, _, conn = database
    _run(conn, status=run_status)
    original = _tool(conn, **options)
    conn.commit()
    receipt = retention.slim_terminal_tool_outcomes_step(conn, cutoff=1000, max_rows=8)
    assert receipt["slimmed"] == receipt["bytes"] == 0
    assert conn.execute("SELECT outcome_json FROM tool_operations").fetchone()[0] == original


@pytest.mark.parametrize("table,step", [
    ("tool_operations", retention.slim_terminal_tool_outcomes_step),
    ("runtime_events", retention.prune_terminal_runtime_events_step),
])
def test_persisted_cursor_resumes_across_connections_and_resets_at_tail(database, table, step):
    _, repo, conn = database
    _run(conn)
    for index in range(5):
        (_tool if table == "tool_operations" else _event)(conn, str(index))
    conn.commit()
    first = step(conn, cutoff=1000, max_rows=2)
    assert (first["cursor"], first["complete"], first["items"]) == (2, False, 2)
    with repo.transaction() as second_connection:
        second = step(second_connection, cutoff=1000, max_rows=2)
    assert (second["cursor"], second["complete"], second["items"]) == (4, False, 2)
    with repo.transaction() as third_connection:
        third = step(third_connection, cutoff=1000, max_rows=2)
    assert (third["cursor"], third["complete"], third["items"]) == (0, True, 1)
    assert conn.execute("SELECT value FROM metadata WHERE key=?",
                        ("history_retention_cursor:" + table,)).fetchone()[0] == "0"


@pytest.mark.parametrize("table,step", [
    ("tool_operations", retention.slim_terminal_tool_outcomes_step),
    ("runtime_events", retention.prune_terminal_runtime_events_step),
])
def test_recent_row_is_passed_over_and_later_old_rows_are_processed(database, table, step):
    # S2-4：近期行不再结束本轮。排在它后面的旧行同一轮就被处理，近期行原样保留到它自己到期。
    _, _, conn = database
    _run(conn)
    add = _tool if table == "tool_operations" else _event
    add(conn, "old")
    add(conn, "boundary", created=1000)
    add(conn, "later-old")
    conn.commit()
    column = "outcome_json" if table == "tool_operations" else "event_id"

    def processed(rowid):
        row = conn.execute(f"SELECT {column} FROM {table} WHERE rowid=?", (rowid,)).fetchone()
        return row is None if table == "runtime_events" else json.loads(row[0]).get("retention") == "slimmed"

    result = step(conn, cutoff=1000, max_rows=8)
    # 老化窗口读 old 与 boundary 后停下；前沿从 boundary 之后接着读到 later-old 并处理它。
    assert (result["cursor"], result["complete"], result["items"]) == (0, True, 3)
    assert (processed(1), processed(2), processed(3)) == (True, False, True)
    again = step(conn, cutoff=1000, max_rows=8)
    # 前沿已越过 later-old，不再重读；老化窗口照旧复访到 boundary 为止。
    assert (again["cursor"], again["complete"], again["items"]) == (
        0, True, 2 if table == "tool_operations" else 1)
    assert again.get("slimmed", 0) == again.get("deleted_events", 0) == 0
    for _ in range(3):
        result = step(conn, cutoff=2000, max_rows=2)
        assert result["items"] <= 2
        if result["complete"]:
            break
    assert result["complete"] and result["cursor"] == 0
    assert processed(2)


@pytest.mark.parametrize("table,step", [
    ("tool_operations", retention.slim_terminal_tool_outcomes_step),
    ("runtime_events", retention.prune_terminal_runtime_events_step),
])
def test_protected_head_is_read_once_while_the_frontier_catches_up(database, table, step):
    # 表头是一批暂时不能删的旧行，中间一条近期行，后面一长串可处理的旧行。一次补扫里表头只读一圈，
    #   其余额度都用来往后追；从前每往后推进几行就把表头整批重读一遍。
    _, _, conn = database
    _run(conn)
    _run(conn, "active", status="running", task="active-task", attempt="running")
    add = (lambda name, **kw: _tool(conn, name, outcome="{}", **kw)) if table == "tool_operations" else (
        lambda name, **kw: _event(conn, name, **{**kw, **({"task": "active-task"} if kw.get("run") else {})}))
    for index in range(20):
        add(f"kept-{index}", run="active")
    add("recent", created=1000)
    for index in range(200):
        add(f"late-{index}")
    conn.commit()
    read, handled = [], 0
    while True:
        result = step(conn, cutoff=1000, max_rows=8)
        read.append(result["items"])
        handled += result.get("slimmed", 0) + result.get("deleted_events", 0)
        if result["complete"]:
            break
        assert len(read) < 100
    assert handled == 200
    assert sum(read) == 221
    assert result["cursor"] == 0


def _legacy_due_prefix(rows, cutoff, time_column):
    # S2-4 之前的窗口：遇到第一条近期行就停，只返回它之前的行。
    prefix = []
    for row in rows:
        if row[time_column] >= cutoff:
            break
        prefix.append(row)
    return prefix


@pytest.mark.parametrize("seed", range(6))
def test_window_due_rows_are_the_legacy_prefix_plus_out_of_order_old_rows(database, seed):
    # S2-4 影子比对：同一批行上，新窗口的到期行 = 旧窗口给出的前缀 + 排在第一条近期行之后的乱序旧行；
    #   到期判定（created_at < cutoff）不变，变的只是覆盖。
    import random

    _, _, conn = database
    _run(conn)
    chooser = random.Random(seed)
    for index in range(40):
        _event(conn, f"e{index}", created=chooser.choice((100, 100, 100, 2000)))
    conn.commit()
    query = "SELECT seq,created_at,agent_run_id,task_run_id FROM runtime_events WHERE seq>? ORDER BY seq LIMIT ?"
    rows = conn.execute(query, (0, 64)).fetchall()
    due, cursor, complete, items = retention._history_scan(
        conn, table="runtime_events", key="seq", query=query, cutoff=1000, max_rows=64, time_column=1)
    legacy = _legacy_due_prefix(rows, 1000, 1)
    assert (cursor, complete, items) == (0, True, 40)
    assert due[:len(legacy)] == legacy
    assert due[len(legacy):] == [row for row in rows[len(legacy):] if row[1] < 1000]
    assert due == [row for row in rows if row[1] < 1000]


def test_event_pruning_protects_active_attempts_unknown_ids_and_pending_recovery(database):
    _, repo, conn = database
    _run(conn)
    _run(conn, "active", status="running", task="active-task", attempt="running")
    _run(conn, "unsettled", task="unsettled-task", attempt="running")
    _event(conn, "terminal")
    _event(conn, "active", run="active", task="active-task")
    _event(conn, "unsettled", run="unsettled", task="unsettled-task")
    _event(conn, "task-only", run="", task="task")
    _event(conn, "active-task-only", run="", task="active-task")
    _event(conn, "anonymous", run="", task="")
    _event(conn, "missing-run", run="missing", task="task")
    _event(conn, "missing-task", run="", task="missing")
    _event(conn, "recent", created=1000)
    conn.commit()
    before = repo.pending_events_page("test.pending", consumed_event_type="test.consumed", consumer="retention-test")
    result = retention.prune_terminal_runtime_events_step(conn, cutoff=1000, max_rows=30)
    assert result["deleted_events"] == 2
    remaining = {row[0] for row in conn.execute("SELECT event_id FROM runtime_events")}
    assert remaining == {"active", "unsettled", "active-task-only", "anonymous", "missing-run", "missing-task", "recent"}
    after = repo.pending_events_page("test.pending", consumed_event_type="test.consumed", consumer="retention-test")
    assert "active" in {row["event_id"] for row in before} & {row["event_id"] for row in after}
    assert conn.execute("SELECT value FROM metadata WHERE key LIKE 'event_recovery_cursor:%'").fetchone() is not None




def test_llm_records_use_owner_cutoff_terminal_states_and_existing_time_index(database):
    _, _, conn = database
    for status in ("completed", "failed", "cancelled", "running", "finished", "unknown", "done"):
        _llm(conn, status, status=status)
    _llm(conn, "other-owner", owner="other")
    _llm(conn, "boundary", created=1000)
    conn.commit()
    plan = conn.execute("EXPLAIN QUERY PLAN SELECT record_id FROM llm_call_records "
                        "WHERE owner_id=? AND created_at<? AND status IN ('completed','failed','cancelled') "
                        "ORDER BY created_at,record_id LIMIT ?", ("owner", 1000, 2)).fetchall()
    assert any("idx_llm_records_owner_created" in row[3] for row in plan)
    first = retention.prune_llm_call_records_step(conn, owner_id="owner", cutoff=1000, max_rows=2)
    assert first["deleted_llm_records"] == first["items"] == 2 and not first["complete"]
    second = retention.prune_llm_call_records_step(conn, owner_id="owner", cutoff=1000, max_rows=2)
    assert second["deleted_llm_records"] == 1 and second["complete"]
    assert {row[0] for row in conn.execute("SELECT record_id FROM llm_call_records")} == {
        "other-owner", "boundary", "running", "finished", "unknown", "done"}


def test_llm_absent_table_is_not_recreated(database):
    _, _, conn = database
    conn.execute("DROP TABLE llm_call_records")
    conn.commit()
    assert retention.prune_llm_call_records_step(conn, owner_id="owner", cutoff=1000, max_rows=8) == {
        "skipped": "table_absent"}
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='llm_call_records'").fetchone() is None


@pytest.mark.parametrize("kind", ["tools", "events", "llm"])
def test_select_count_is_constant_and_mutation_count_is_bounded(database, kind):
    _, _, conn = database
    _run(conn)
    for index in range(20):
        identity = str(index)
        if kind == "tools":
            _tool(conn, identity)
        elif kind == "events":
            # 每片同时包含 run 事件与 task-only 事件，覆盖所有批量状态查询。
            _event(conn, identity, run="run" if index % 2 else "")
        else:
            _llm(conn, identity)
    conn.commit()
    statements = []
    conn.set_trace_callback(statements.append)
    counts = []
    for limit in (2, 8):
        statements.clear()
        if kind == "tools":
            result = retention.slim_terminal_tool_outcomes_step(conn, cutoff=1000, max_rows=limit)
            assert result["slimmed"] <= limit
        elif kind == "events":
            result = retention.prune_terminal_runtime_events_step(conn, cutoff=1000, max_rows=limit)
            assert result["deleted_events"] <= limit
        else:
            result = retention.prune_llm_call_records_step(conn, owner_id="owner", cutoff=1000, max_rows=limit)
            assert result["deleted_llm_records"] <= limit
        assert result["items"] <= limit
        counts.append(sum(sql.lstrip().upper().startswith("SELECT") for sql in statements))
    # 单调前沿（S2-4）每片固定多三条 SELECT：前沿与首轮标记两次 metadata 读取、一次越界探测；与片大小无关。
    # 瘦身撤外置结果引用前探一次引用表是否存在（S2-5），也是每片固定一条。
    assert counts == {"tools": [8, 8], "events": [8, 8], "llm": [2, 2]}[kind]
    conn.set_trace_callback(None)


@pytest.mark.parametrize("step", [retention.slim_terminal_tool_outcomes_step,
                                  retention.prune_terminal_runtime_events_step])
def test_failed_batch_rolls_back_both_mutations_and_cursor(database, step):
    _, _, conn = database
    _run(conn)
    original = _tool(conn)
    _event(conn, "event")
    conn.commit()
    conn.execute("CREATE TRIGGER reject_cursor BEFORE INSERT ON metadata "
                 "WHEN NEW.key LIKE 'history_retention_cursor:%' BEGIN SELECT RAISE(ABORT,'cursor rejected'); END")
    with pytest.raises(sqlite3.IntegrityError, match="cursor rejected"):
        step(conn, cutoff=1000, max_rows=8)
    assert not conn.in_transaction
    assert conn.execute("SELECT outcome_json FROM tool_operations").fetchone()[0] == original
    assert conn.execute("SELECT count(*) FROM runtime_events").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM metadata WHERE key LIKE 'history_retention_cursor:%'").fetchone()[0] == 0


def test_lane_missing_database_is_complete_without_creating_owner(tmp_path):
    home = home_paths(tmp_path / "missing")
    assert retention.maintain_runtime_history_lane(_request(home)) == {
        "cursor": {}, "complete": True, "items": 0, "bytes": 0}
    assert not home.owner_home_dir.exists()


def test_lane_uses_v2_policy_separate_cutoffs_and_owner_under_write_gate(database, expire_first_vacuum):
    home, _, conn = database
    now = 200 * 86400
    _run(conn)
    _tool(conn, "old-tool", created=now - 31 * 86400, settled=now - 31 * 86400)
    _tool(conn, "recent-tool", created=now - 29 * 86400, settled=now - 29 * 86400)
    _event(conn, "old-event", created=now - 181 * 86400)
    _event(conn, "recent-event", created=now - 179 * 86400)
    _llm(conn, "old-llm", owner=home.owner_id, created=now - 181 * 86400)
    _llm(conn, "recent-llm", owner=home.owner_id, created=now - 179 * 86400)
    _llm(conn, "other-owner", owner="other", created=now - 181 * 86400)
    conn.commit()
    commits = []

    def commit(operation):
        commits.append(True)
        return operation()

    request = _request(home, now=now, commit=commit)
    receipt = retention.maintain_runtime_history_lane(request)
    # S2-6 的删除合同是第四步：首片是影子周期，读完两行工具操作、不删。
    # S2-6b 的任务树与墓碑过期是第五、六步，同样各借一次写门；本库无任务行、无墓碑，不增读取条数。
    # B2 wave 2（F1）：影子周期读完即切删除模式、这一批不算完成，同一次调用的追赶轮再借一次写门跑删除周期（未到窗口，不删）。
    assert len(commits) == 7
    assert receipt["slimmed"] == receipt["deleted_events"] == receipt["deleted_llm_records"] == 1
    assert receipt["retire_candidates"] == receipt["retired_tool_operations"] == 0
    assert receipt["task_tree_candidates"] == receipt["retired_task_trees"] == 0
    assert receipt["tombstone_candidates"] == receipt["expired_tombstones"] == 0
    # B2 wave 2（F1）：删除周期那一批再读两行工具操作（7 + 2）。
    assert receipt["items"] == 9 and receipt["bytes"] > 0
    assert receipt["cursor"] == {"tool_operations": 0, "runtime_events": 0, "tool_operations_retire": 0,
                                 "task_trees_retire": 0, "tool_operation_tombstones": 0, "llm_call_records": ""}
    finished = _finish_physical_retention(request, receipt)
    assert finished["complete"] and finished["cursor"] == receipt["cursor"]
    assert {row[0] for row in conn.execute("SELECT record_id FROM llm_call_records")} == {"recent-llm", "other-owner"}


@pytest.mark.parametrize("days", [0, -1])
def test_disabled_policy_days_do_not_run_steps(database, monkeypatch, days):
    from agent_py_agent.agent.memory_store import retention_scan

    home, _, conn = database
    _run(conn)
    original = _tool(conn)
    _event(conn, "event")
    _llm(conn, "llm", owner=home.owner_id)
    conn.commit()
    # S2-6b 的任务树与墓碑过期窗口由 completed_task_days 启用，关闭它同样不进写门。
    policy = replace(MemoryRetentionPolicy(), tool_output_days_after_terminal=days, audit_days=days,
                     completed_task_days=days)
    if days == 0:
        home.owner_retention_json.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    else:
        monkeypatch.setattr(retention_scan, "_load_policy", lambda path: (policy, None))

    def unexpected_write(operation):
        pytest.fail("关闭保留天数后仍进入写门")

    receipt = retention.maintain_runtime_history_lane(_request(home, commit=unexpected_write))
    assert receipt["complete"] and receipt["items"] == receipt["slimmed"] == 0
    assert conn.execute("SELECT outcome_json FROM tool_operations").fetchone()[0] == original
    assert conn.execute("SELECT count(*) FROM runtime_events").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM llm_call_records").fetchone()[0] == 1


@pytest.mark.parametrize("reason", ["request_hold", "policy_hold", "maintenance_disabled", "bad_policy"])
def test_lane_protection_and_unreadable_policy_do_not_mutate(database, reason):
    home, _, conn = database
    _run(conn)
    original = _tool(conn)
    conn.commit()
    policy = MemoryRetentionPolicy()
    if reason == "policy_hold":
        policy = replace(policy, legal_hold=True)
    elif reason == "maintenance_disabled":
        policy = replace(policy, maintenance_enabled=False)
    home.owner_retention_json.write_text("{" if reason == "bad_policy" else json.dumps(policy.to_dict()), encoding="utf-8")
    result = retention.maintain_runtime_history_lane(_request(home, legal_hold=reason == "request_hold"))
    assert result["items"] == 0
    assert result["complete"] is (reason != "bad_policy")
    assert conn.execute("SELECT outcome_json FROM tool_operations").fetchone()[0] == original


@pytest.mark.parametrize("items,expired", [(0, False), (10, True)])
def test_lane_exhausted_budget_preserves_rows_and_persistent_cursor(database, items, expired):
    home, _, conn = database
    _run(conn)
    original = _tool(conn)
    conn.execute("INSERT INTO metadata(key,value) VALUES('history_retention_cursor:tool_operations','7')")
    conn.commit()
    result = retention.maintain_runtime_history_lane(_request(
        home, items=items, deadline=time.monotonic() - 1 if expired else None, cursor={"tool_operations": 99}))
    assert not result["complete"] and result["items"] == 0 and result["cursor"]["tool_operations"] == 7
    assert conn.execute("SELECT outcome_json FROM tool_operations").fetchone()[0] == original


def test_lane_checks_time_between_steps_and_keeps_committed_progress(database):
    home, _, conn = database
    _run(conn)
    _tool(conn)
    _event(conn, "event")
    conn.commit()
    request = _request(home, deadline=time.monotonic() + 60)

    def commit(operation):
        result = operation()
        object.__setattr__(request.budget, "deadline", time.monotonic() - 1)
        return result

    request = replace(request, commit=commit)
    result = retention.maintain_runtime_history_lane(request)
    assert not result["complete"] and result["slimmed"] == 1 and result["deleted_events"] == 0
    assert conn.execute("SELECT count(*) FROM runtime_events").fetchone()[0] == 1


def test_lane_total_items_respect_request_and_retention_scan_slice_limit(database, monkeypatch):
    from agent_py_agent.agent.memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES

    home, _, conn = database
    _run(conn)
    for index in range(150):
        _tool(conn, str(index))
        _event(conn, str(index))
        _llm(conn, str(index), owner=home.owner_id)
    conn.commit()
    # B2 wave 2（F2）：条数额度是每一批（一个短事务）的行数上限，一次调用在时间片内连续跑多批；逐批核对上限。
    batches = []
    for name in ("slim_terminal_tool_outcomes_step", "prune_terminal_runtime_events_step", "prune_llm_call_records_step"):
        original = getattr(retention, name)

        def recorded(conn, *, original=original, max_rows, **kwargs):
            result = original(conn, max_rows=max_rows, **kwargs)
            batches.append((max_rows, result["items"]))
            return result

        monkeypatch.setattr(retention, name, recorded)
    for limit in (6, 1000):
        batches.clear()
        result = retention.maintain_runtime_history_lane(_request(home, items=limit))
        cap = min(limit, RETENTION_SCAN_SLICE_ENTRIES)
        assert batches and all(items <= rows <= cap for rows, items in batches), batches
        assert result["items"] >= sum(items for _, items in batches)
        assert sum(result[key] for key in ("slimmed", "deleted_events", "deleted_llm_records")) <= result["items"]
        assert all(result[key] > 0 for key in ("slimmed", "deleted_events", "deleted_llm_records"))
        if limit == 6:
            assert not result["complete"]
        else:
            assert result["items"] >= RETENTION_SCAN_SLICE_ENTRIES


def test_lane_does_not_install_an_absent_llm_table(database):
    home, _, conn = database
    conn.execute("DROP TABLE llm_call_records")
    conn.commit()
    request = _request(home)
    for _ in range(32):
        result = retention.maintain_runtime_history_lane(request)
        assert result["deleted_llm_records"] == 0, result
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='llm_call_records'").fetchone() is None
        if result["complete"]:
            break
        assert result.get("deferred_reason") in {"budget_exhausted", "vacuum_pending"}, result
        request = replace(request, cursor=result["cursor"])
    else:
        pytest.fail(f"有界续作后保留通道仍未完成：{result}")


def test_lane_rechecks_run_status_after_waiting_for_write_gate(database):
    home, repo, conn = database
    _run(conn)
    original = _tool(conn)
    conn.commit()
    entered, proceed = threading.Event(), threading.Event()
    results, errors = [], []

    def commit(operation):
        entered.set()
        assert proceed.wait(5)
        return operation()

    def worker():
        try:
            results.append(retention.maintain_runtime_history_lane(_request(home, commit=commit)))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(5)
        with repo.transaction() as writer:
            writer.execute("UPDATE agent_runs SET status='running' WHERE agent_run_id='run'")
    finally:
        proceed.set()
        thread.join(5)
    assert not thread.is_alive() and not errors
    assert results[0]["slimmed"] == 0
    assert conn.execute("SELECT outcome_json FROM tool_operations").fetchone()[0] == original


@pytest.mark.parametrize("changed_column,changed_value", [("status", "UNKNOWN"), ("updated_at", 999)])
def test_tool_cas_does_not_replace_a_changed_row(database, changed_column, changed_value):
    _, _, conn = database
    _run(conn)
    original = _tool(conn)
    conn.commit()

    class ChangedConnection:
        """在读原文后、CAS 前注入确定性交错，模拟旧行快照不再匹配。"""

        def __getattr__(self, name):
            return getattr(conn, name)

        def execute(self, sql, parameters=()):
            if sql.startswith("UPDATE tool_operations SET outcome_json="):
                conn.execute(f"UPDATE tool_operations SET {changed_column}=? WHERE operation_id='op'", (changed_value,))
            return conn.execute(sql, parameters)

    result = retention.slim_terminal_tool_outcomes_step(ChangedConnection(), cutoff=1000, max_rows=8)
    assert result["slimmed"] == result["bytes"] == 0
    assert conn.execute("SELECT outcome_json FROM tool_operations").fetchone()[0] == original


@pytest.mark.parametrize("table,step,counter", [
    ("tool_operations", retention.slim_terminal_tool_outcomes_step, "slimmed"),
    ("runtime_events", retention.prune_terminal_runtime_events_step, "deleted_events"),
])
def test_protected_head_does_not_block_later_rows_and_is_revisited(database, table, step, counter):
    _, _, conn = database
    _run(conn, "protected", status="running", task="protected-task", attempt="running")
    _run(conn)
    add = _tool if table == "tool_operations" else _event
    add(conn, "protected", run="protected")
    add(conn, "eligible")
    add(conn, "recent", created=1000)
    conn.commit()
    first_cycle = [step(conn, cutoff=1000, max_rows=1) for _ in range(3)]
    assert [result[counter] for result in first_cycle] == [0, 1, 0]
    assert [result["items"] for result in first_cycle] == [1, 1, 1]
    assert first_cycle[-1]["complete"] and first_cycle[-1]["cursor"] == 0
    conn.execute("UPDATE agent_runs SET status='done' WHERE agent_run_id='protected'")
    conn.execute("UPDATE agent_attempts SET status='done' WHERE agent_run_id='protected'")
    conn.commit()
    later = [step(conn, cutoff=1000, max_rows=1) for _ in range(3)]
    assert sum(result[counter] for result in later) == 1
    assert all(result["items"] <= 1 for result in later)
    assert later[-1]["cursor"] == 0
    assert conn.execute("SELECT status,updated_at FROM agent_runs WHERE agent_run_id='protected'"
                        ).fetchone() == ("done", 101)


@pytest.mark.parametrize("table,step", [
    ("tool_operations", retention.slim_terminal_tool_outcomes_step),
    ("runtime_events", retention.prune_terminal_runtime_events_step),
])
def test_recent_boundary_work_is_independent_of_history_size(database, table, step, record_testsuite_property):
    _, _, conn = database
    _run(conn)
    add = _tool if table == "tool_operations" else _event
    add(conn, "old")
    add(conn, "recent", created=1000)
    sizes, work = (128, 100000), []

    def measure():
        instructions, statements = [], []
        conn.execute("BEGIN")
        conn.set_progress_handler(lambda: instructions.append(1) and 0, 1)
        conn.set_trace_callback(statements.append)
        try:
            result = step(conn, cutoff=1000, max_rows=8)
        finally:
            conn.set_progress_handler(None, 0)
            conn.set_trace_callback(None)
            conn.rollback()
        assert result["complete"] and result["cursor"] == 0 and result["items"] == 2
        return {"vm_steps": len(instructions), "statements": len(statements), "items": result["items"]}

    for size in sizes:
        existing = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for index in range(existing, size):
            add(conn, f"tail-{index}", created=1000)
        # S2-4：稳态下前沿已追平到尾部（一次性回扫只发生一次），这里直接把它放到尾部再比对边界工作量。
        key = "rowid" if table == "tool_operations" else "seq"
        conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     ("history_retention_frontier:" + table,
                      str(conn.execute(f"SELECT max({key}) FROM {table}").fetchone()[0])))
        conn.commit()
        measure()  # 首次准备语句及已知进程资源不参与规模对照。
        work.append(measure())
    record_testsuite_property("runtime_boundary_work_" + table, json.dumps({"sizes": sizes, "work": work}))
    assert work[0]["vm_steps"] > 0
    assert work[1] == work[0]


@pytest.mark.parametrize("step", [retention.slim_terminal_tool_outcomes_step,
                                  retention.prune_terminal_runtime_events_step])
@pytest.mark.parametrize("max_rows", [0, -1, True, 1.5, "1", None])
def test_invalid_window_budget_keeps_value_error_and_cursor(database, step, max_rows):
    _, _, conn = database
    conn.execute("INSERT INTO metadata(key,value) VALUES('history_retention_cursor:tool_operations','7')")
    conn.execute("INSERT INTO metadata(key,value) VALUES('history_retention_cursor:runtime_events','7')")
    conn.commit()
    with pytest.raises(ValueError, match="历史保留批次条数必须是正整数"):
        step(conn, cutoff=1000, max_rows=max_rows)
    assert not conn.in_transaction
    assert conn.execute("SELECT value FROM metadata WHERE key LIKE 'history_retention_cursor:%'"
                        ).fetchall() == [("7",), ("7",)]


@pytest.mark.parametrize("table,step", [
    ("tool_operations", retention.slim_terminal_tool_outcomes_step),
    ("runtime_events", retention.prune_terminal_runtime_events_step),
])
@pytest.mark.parametrize("caller_owned", [False, True])
def test_recent_boundary_sql_error_preserves_exception_and_transaction(database, table, step, caller_owned):
    _, _, conn = database
    _run(conn)
    _tool(conn, "behind-cursor", outcome="{}")
    _event(conn, "behind-cursor")
    original = _tool(conn)
    _event(conn, "old")
    _tool(conn, "recent-tool", created=1000)
    _event(conn, "recent-event", created=1000)
    conn.execute("INSERT INTO metadata(key,value) VALUES(?, '1')", ("history_retention_cursor:" + table,))
    conn.execute("CREATE TRIGGER reject_rewind BEFORE UPDATE ON metadata "
                 "WHEN NEW.key LIKE 'history_retention_cursor:%' BEGIN SELECT RAISE(ABORT,'rewind rejected'); END")
    conn.commit()
    errors = []

    class ObservedConnection:
        def __getattr__(self, name):
            return getattr(conn, name)

        def execute(self, sql, parameters=()):
            try:
                return conn.execute(sql, parameters)
            except sqlite3.Error as exc:
                errors.append(exc)
                raise

    if caller_owned:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO metadata(key,value) VALUES('caller-marker','pending')")
    with pytest.raises(sqlite3.IntegrityError, match="rewind rejected") as caught:
        step(ObservedConnection(), cutoff=1000, max_rows=8)
    assert errors == [caught.value] and errors[0] is caught.value
    assert caught.value.__cause__ is None
    assert conn.in_transaction is caller_owned
    assert conn.execute("SELECT value FROM metadata WHERE key=?",
                        ("history_retention_cursor:" + table,)).fetchone() == ("1",)
    if caller_owned:
        assert conn.execute("SELECT value FROM metadata WHERE key='caller-marker'").fetchone() == ("pending",)
        if table == "tool_operations":
            assert json.loads(conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id='op'"
                                           ).fetchone()[0])["retention"] == "slimmed"
        else:
            assert conn.execute("SELECT count(*) FROM runtime_events WHERE event_id='old'").fetchone()[0] == 0
        conn.rollback()
    assert conn.execute("SELECT outcome_json FROM tool_operations WHERE operation_id='op'").fetchone()[0] == original
    assert conn.execute("SELECT count(*) FROM runtime_events WHERE event_id='old'").fetchone()[0] == 1
    assert conn.execute("SELECT value FROM metadata WHERE key=?",
                        ("history_retention_cursor:" + table,)).fetchone() == ("1",)
    assert conn.execute("SELECT count(*) FROM metadata WHERE key='caller-marker'").fetchone()[0] == 0


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 原生 FD 目录")
def test_repeated_lane_success_and_sql_error_release_all_descriptors(database, record_testsuite_property, expire_first_vacuum):
    home, _, conn = database
    _run(conn)
    _tool(conn)
    _event(conn, "old")
    _tool(conn, "recent-tool", created=200 * 86400)
    _event(conn, "recent-event", created=200 * 86400)
    conn.commit()

    def exercise():
        expire_first_vacuum()
        # 通道共六步（S2-6b 起），首轮每步限额为剩余条数除以剩余步数；18 条让各读两行的前三步限额都不少于 3，
        # 首轮即读到尽头、确认完成，逻辑裁剪一片完成，不依赖 25ms 续轮时间。
        request = _request(home, items=18)
        result = retention.maintain_runtime_history_lane(request)
        assert result["items"] <= 18
        assert result["cursor"]["tool_operations"] == result["cursor"]["runtime_events"] == 0
        assert _finish_physical_retention(request, result)["complete"]
        conn.execute("CREATE TRIGGER reject_lane_cursor BEFORE INSERT ON metadata "
                     "WHEN NEW.key LIKE 'history_retention_cursor:%' "
                     "BEGIN SELECT RAISE(ABORT,'lane cursor rejected'); END")
        conn.commit()
        try:
            with pytest.raises(sqlite3.IntegrityError, match="lane cursor rejected"):
                retention.maintain_runtime_history_lane(_request(home, items=8))
        finally:
            conn.execute("DROP TRIGGER reject_lane_cursor")
            conn.commit()

    exercise()
    root = Path("/proc/self/fd") if Path("/proc/self/fd").is_dir() else Path("/dev/fd")
    before = len(os.listdir(root))
    for _ in range(30):
        exercise()
    fd_delta = len(os.listdir(root)) - before
    record_testsuite_property("runtime_history_fd_delta", fd_delta)
    assert fd_delta == 0


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 原生 FD 目录")
@pytest.mark.parametrize("code,category", [
    (sqlite3.SQLITE_BUSY, "busy"), (sqlite3.SQLITE_LOCKED, "locked"), (sqlite3.SQLITE_ERROR, None),
])
def test_vacuum_failure_closes_transaction_preserves_cause_and_leaks_no_fds(
    database, monkeypatch, record_testsuite_property, code, category,
):
    from agent_py_agent.agent.local_storage.maintenance import (
        LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT,
    )

    home, repo, conn = database
    _run(conn)
    _tool(conn, outcome=json.dumps({"output": "x" * (9 * 1024 * 1024)}))
    conn.commit()
    retention.slim_terminal_tool_outcomes_step(conn, cutoff=1000, max_rows=8)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    free_before = conn.execute("PRAGMA freelist_count").fetchone()[0]
    assert free_before >= LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT
    repo = RuntimeRepository(repo.db_path, existing_only=True)
    original_connection = RuntimeRepository._runtime_connection
    opened = []
    error = sqlite3.OperationalError("vacuum interrupted")
    error.sqlite_errorcode = code
    cause = RuntimeError("original failure cause")

    @contextmanager
    def observed_connection(self):
        with original_connection(self) as borrowed:
            opened.append(borrowed)

            class InterruptedConnection:
                def __getattr__(self, name):
                    return getattr(borrowed, name)

                def execute(self, sql, parameters=()):
                    cursor = borrowed.execute(sql, parameters)
                    if sql.startswith("PRAGMA incremental_vacuum("):
                        cursor.fetchall()
                        assert borrowed.in_transaction
                        raise error from cause
                    return cursor

            yield InterruptedConnection()

    monkeypatch.setattr(RuntimeRepository, "_runtime_connection", observed_connection)

    def exercise():
        receipt = {"complete": True}
        request = _request(home)
        if category is None:
            with pytest.raises(sqlite3.OperationalError) as caught:
                retention._runtime_history_vacuum(repo, repo.db_path, request, request.budget, receipt=receipt)
            assert caught.value is error
        else:
            assert retention._runtime_history_vacuum(
                repo, repo.db_path, request, request.budget, receipt=receipt) == 0
            assert receipt == {"complete": False, "deferred_reason": category}
        assert error.__cause__ is cause
        for borrowed in opened:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                borrowed.execute("SELECT 1")
        opened.clear()
        # 失败发生在真实增量回收后、提交前；关闭连接必须回滚这片页变更并释放写锁。
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == free_before
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()

    exercise()
    root = Path("/proc/self/fd") if Path("/proc/self/fd").is_dir() else Path("/dev/fd")
    before = len(os.listdir(root))
    for _ in range(30):
        exercise()
    fd_delta = len(os.listdir(root)) - before
    record_testsuite_property("runtime_vacuum_failure_fd_delta_" + str(code), fd_delta)
    assert fd_delta == 0
