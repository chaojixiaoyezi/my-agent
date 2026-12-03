"""通过调用方持有的 SQLite 连接读取验收所需的运行账本证据。"""

from __future__ import annotations

import json
import sqlite3


def runs_since(conn: sqlite3.Connection, since: float) -> list[dict]:
    rows = conn.execute(
        "SELECT agent_run_id, task_run_id, parent_agent_run_id, delegation_id, role, status, created_at "
        "FROM agent_runs WHERE created_at >= ? ORDER BY created_at",
        (since,),
    ).fetchall()
    return [
        {
            "agent_run_id": r[0],
            "task_run_id": r[1],
            "parent_agent_run_id": r[2],
            "delegation_id": r[3],
            "role": r[4],
            "status": r[5],
            "created_at": r[6],
        }
        for r in rows
    ]


def tool_operations(conn: sqlite3.Connection, run_ids: list[str]) -> list[dict]:
    if not run_ids:
        return []
    marks = ",".join("?" * len(run_ids))
    rows = conn.execute(
        f"SELECT operation_id, agent_run_id, attempt_id, operation_type, canonical_scope, status, "
        f"outcome_json, created_at FROM tool_operations WHERE agent_run_id IN ({marks}) "
        f"ORDER BY created_at",
        run_ids,
    ).fetchall()
    out = []
    for r in rows:
        op = {
            "operation_id": r[0],
            "agent_run_id": r[1],
            "attempt_id": r[2],
            "operation_type": r[3],
            "canonical_scope": r[4],
            "status": r[5],
            "outcome_json": r[6],
            "created_at": r[7],
        }
        try:
            op["outcome"] = json.loads(op["outcome_json"] or "{}")
        except json.JSONDecodeError:
            op["outcome"] = {"_parse_error": True}
        out.append(op)
    return out


def completed_run_events(conn: sqlite3.Connection, runs: list[dict]) -> dict:
    """按运行 ID 收集完成事件，各运行内按序号排列。"""
    result = {}
    for run in runs:
        rows = conn.execute(
            "SELECT event_type, payload_json FROM runtime_events "
            "WHERE agent_run_id = ? AND event_type = 'agent_run.completed' ORDER BY seq",
            (run["agent_run_id"],),
        ).fetchall()
        result[run["agent_run_id"]] = [
            {"event_type": r[0], "payload_json": r[1]} for r in rows
        ]
    return result
