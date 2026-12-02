"""B2 rtdb：runtime.db 工具结果正文按预览大小外置，存量行由 runtime_history 通道沿单调前沿分片外置。"""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings.defaults import default_config_int
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest, validate_lane_receipt

# 介于预览上限与旧外置门槛（32000）之间：旧代码一律内联，新代码一律外置。
BODY_CHARS = 6_000
OPEN_BUDGET = StorageLaneBudget(None, None, None)


@pytest.fixture
def database(tmp_path):
    home = home_paths(tmp_path / "isolated")
    home.owner_home_dir.mkdir(parents=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8")
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    conn = sqlite3.connect(repo.db_path)
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES('tr','task','done',1,2)")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,created_at,updated_at) "
                 "VALUES('run','tr','done',1,2)")
    conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at) "
                 "VALUES('attempt-run','run',1,'done',1,2)")
    conn.commit()
    try:
        yield home, conn
    finally:
        conn.close()


def _outcome(index, *, chars=BODY_CHARS, effect="confirmed"):
    result = {"tool": "shell", "ok": True, "output": f"{index}:" + "结果line " * (chars // 7),
              "result_envelope": {"exit_code": 0}, "effect_outcome": effect, "handler_executed": True,
              "redacted_input": {"command": f"cat file-{index}"}}
    return json.dumps({"schema": "managed_operation.v1", "args_hash": f"hash-{index}", "idempotency_key": f"key-{index}",
                       "idempotency_scope": "operation", "idempotency_namespace": "ns", "task_id": "task",
                       "resource_scopes": [], "result": result, "error_code": "", "unknown_reason": ""},
                      ensure_ascii=False)


def _tool(conn, index, *, status="SUCCEEDED", settled=100.0, outcome=None):
    outcome = _outcome(index) if outcome is None else outcome
    conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                 "tool_operation_generation,operation_type,status,handler_started_at,settled_at,outcome_json,"
                 "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (f"op-{index:04d}", "run", "attempt-run", 1, index + 1, "shell", status, 50.0, settled, outcome,
                  50.0 + index, 101.0 + index))
    return outcome


def _rows(conn):
    return {row[0]: row[1:] for row in conn.execute(
        "SELECT operation_id,status,updated_at,outcome_json FROM tool_operations ORDER BY rowid").fetchall()}


def _refs(conn):
    return dict(conn.execute("SELECT operation_id,blob_ref FROM tool_operation_result_blobs").fetchall())


def test_settle_trigger_moves_bodies_above_the_preview_size():
    bound = blobs.tool_result_inline_max_chars()
    assert bound == default_config_int("tool_output_preview_chars")
    assert bound < BODY_CHARS < default_config_int("tool_output_externalize_min_chars")
    result = json.loads(_outcome(1))["result"]
    slim, blob = blobs.externalize_tool_result(result)
    assert blob is not None and slim["output"] == "" and slim["externalized"]["bytes"] == len(blob.data)
    small = {"ok": True, "output": "x" * (bound // 2)}
    assert blobs.externalize_tool_result(small) == (small, None)


def test_offload_step_bounds_each_slice_and_judges_each_row_once(database):
    home, conn = database
    originals = {f"op-{index:04d}": _tool(conn, index) for index in range(25)}
    conn.commit()
    calls, examined = 0, []
    while True:
        result = retention.offload_terminal_tool_outcomes_step(
            conn, cutoff=0, max_rows=10, budget=OPEN_BUDGET, owner_home=home.owner_home_dir)
        calls += 1
        examined.append(result["items"])
        # 单片检查量只随片大小增长，与历史行数无关。
        assert result["items"] <= 10
        if result["complete"]:
            break
    assert examined == [10, 10, 5] and calls == 3
    refs = _refs(conn)
    assert sorted(refs) == sorted(originals)
    for operation_id, (status, updated_at, outcome) in _rows(conn).items():
        original = json.loads(originals[operation_id])
        stored = json.loads(outcome)
        assert status == "SUCCEEDED" and updated_at == 101.0 + int(operation_id[3:])
        assert len(outcome) < blobs.tool_result_inline_max_chars()
        assert {key: value for key, value in stored.items() if key != "result"} == {
            key: value for key, value in original.items() if key != "result"}
        assert blobs.rehydrate_tool_result(stored["result"], home.owner_home_dir) == original["result"]
        assert stored["result"]["externalized"]["ref"] == refs[operation_id]
    # 前沿只前进：追平后再调用不重读任何旧行。
    again = retention.offload_terminal_tool_outcomes_step(
        conn, cutoff=0, max_rows=10, budget=OPEN_BUDGET, owner_home=home.owner_home_dir)
    assert again["items"] == 0 and again["complete"] and again["offloaded_results"] == 0


def test_offload_skips_unsettled_pending_slimmed_and_small_rows(database):
    home, conn = database
    kept = {
        "op-0000": _tool(conn, 0, status="EXECUTING", settled=0.0),
        "op-0001": _tool(conn, 1, status="UNKNOWN", settled=0.0),
        "op-0002": _tool(conn, 2, status="FAILED", outcome=_outcome(2, effect="unknown")),
        "op-0003": _tool(conn, 3, outcome=_outcome(3, chars=100)),
        "op-0004": _tool(conn, 4, outcome=json.dumps({"retention": "slimmed", "original_bytes": 9})),
        "op-0005": _tool(conn, 5, outcome="not json"),
    }
    moved = _tool(conn, 6, status="FAILED")
    conn.commit()
    result = retention.offload_terminal_tool_outcomes_step(
        conn, cutoff=0, max_rows=50, budget=OPEN_BUDGET, owner_home=home.owner_home_dir)
    assert result["items"] == 7 and result["offloaded_results"] == 1 and result["complete"]
    rows = _rows(conn)
    assert {operation_id: rows[operation_id][2] for operation_id in kept} == kept
    assert list(_refs(conn)) == ["op-0006"] and rows["op-0006"][2] != moved


def test_task_legal_hold_without_a_provable_chain_keeps_rows_inline(database):
    home, conn = database
    original = _tool(conn, 0)
    conn.commit()
    result = retention.offload_terminal_tool_outcomes_step(
        conn, cutoff=0, max_rows=10, budget=OPEN_BUDGET, owner_home=home.owner_home_dir, held_task_ids=("task",))
    assert result["items"] == 1 and result["offloaded_results"] == 0
    assert _rows(conn)["op-0000"][2] == original and _refs(conn) == {}


def test_cas_skips_rows_rewritten_after_the_scan_and_blob_failures_stay_inline(database, monkeypatch):
    home, conn = database
    originals = [_tool(conn, index) for index in range(3)]
    conn.commit()
    real_write = blobs.write_tool_result_blob

    def racing_write(owner_home, blob):
        if blob.digest == blobs.externalize_tool_result(json.loads(originals[0])["result"])[1].digest:
            # 扫描之后、写事务之前，另一写者改写了这一行。
            other = sqlite3.connect(conn_path)
            other.execute("UPDATE tool_operations SET updated_at=updated_at+1 WHERE operation_id='op-0000'")
            other.commit()
            other.close()
        if blob.digest == blobs.externalize_tool_result(json.loads(originals[1])["result"])[1].digest:
            raise OSError("disk full")
        real_write(owner_home, blob)

    conn_path = conn.execute("PRAGMA database_list").fetchone()[2]
    monkeypatch.setattr(retention, "write_tool_result_blob", racing_write)
    result = retention.offload_terminal_tool_outcomes_step(
        conn, cutoff=0, max_rows=10, budget=OPEN_BUDGET, owner_home=home.owner_home_dir)
    rows = _rows(conn)
    assert result["offloaded_results"] == 1 and result["complete"]
    assert rows["op-0000"][2] == originals[0] and rows["op-0001"][2] == originals[1]
    assert list(_refs(conn)) == ["op-0002"]


def test_spent_time_slice_still_progresses_one_row_and_resumes_there(database):
    home, conn = database
    for index in range(3):
        _tool(conn, index)
    conn.commit()
    spent = StorageLaneBudget(None, None, time.monotonic() - 1)
    first = retention.offload_terminal_tool_outcomes_step(
        conn, cutoff=0, max_rows=10, budget=spent, owner_home=home.owner_home_dir)
    second_rowid = conn.execute("SELECT rowid FROM tool_operations WHERE operation_id='op-0001'").fetchone()[0]
    assert first["offloaded_results"] == 1 and not first["complete"] and first["cursor"] == second_rowid - 1
    rest = retention.offload_terminal_tool_outcomes_step(
        conn, cutoff=0, max_rows=10, budget=OPEN_BUDGET, owner_home=home.owner_home_dir)
    assert rest["items"] == 2 and rest["offloaded_results"] == 2 and len(_refs(conn)) == 3


def test_runtime_history_lane_offloads_legacy_inline_history(database):
    home, conn = database
    for index in range(40):
        _tool(conn, index)
    conn.commit()
    before = conn.execute("SELECT sum(length(CAST(outcome_json AS BLOB))) FROM tool_operations").fetchone()[0]
    for _ in range(60):
        receipt = retention.maintain_runtime_history_lane(StorageLaneRequest(
            "runtime_history", home, 200.0, {}, StorageLaneBudget(None, None, None), False, False, None, None))
        validate_lane_receipt(receipt)
        if receipt["complete"]:
            break
    assert receipt["complete"] and len(_refs(conn)) == 40
    after = conn.execute("SELECT sum(length(CAST(outcome_json AS BLOB))) FROM tool_operations").fetchone()[0]
    assert after * 3 < before
    assert receipt["cursor"]["tool_operations_offload"] == conn.execute("SELECT max(rowid) FROM tool_operations"
                                                                        ).fetchone()[0]
