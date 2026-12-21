"""用项目的真 SQLite schema 写独立、仅合成的 2 GiB 级 runtime fixture。"""

from __future__ import annotations

from contextlib import closing
import argparse
import json
import os
import sqlite3
import time
from pathlib import Path

from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

GIB = 1024**3


def bulk(conn, count, rows, now):
    tasks, task_runs, runs, attempts, events, tools, calls = [], [], [], [], [], [], []
    for i in range(rows, rows + count):
        ordinal = f"{i:09}"
        task, tr, ar, attempt = ("heap743-" + p + ordinal for p in ("t", "tr", "r", "a"))
        # 最近已完结事实，远离过期线，避免把大库读成本与一次性清档混在一起。
        t = now - float(24 + i % 7200)
        scope = f"heap743-session-{i % 12000:05}"
        useful = "Review synthetic inventory and retain the checked result. " * (1 + i % 6)
        summary = json.dumps(
            {"message": useful, "fixture_ref": f"{scope}/{ordinal}", "verified": True}, separators=(",", ":")
        )
        tasks.append((task, "local/main", scope, "", f"Stock review {ordinal}", useful, t, t + 1))
        task_runs.append((tr, task, "done", t, t + 1, "{}", t + 1))
        runs.append((ar, tr, ar, "main", "done", attempt, 1, t, t + 1))
        attempts.append((attempt, ar, 1, "done", t, t + 1, "{}"))
        for eid, kind in enumerate(("agent_attempt.started", "agent_run.completed", "task_run.closed")):
            events.append((f"{ar}-e{eid}", kind, attempt, ar, tr, summary, t + eid * 0.2))
        for j in range(2):
            op = f"{ar}-tool{j}"
            # 保持小回执形状，不用超规格 JSON 冒充应外置的大 tool_result。
            out = json.dumps(
                {
                    "status": "success",
                    "tool_result": {
                        "ok": True,
                        "content": useful,
                        "data": {"line_count": 4 + j, "fixture": ordinal},
                    },
                },
                separators=(",", ":"),
            )
            tools.append(
                (
                    op,
                    ar,
                    attempt,
                    1,
                    j + 1,
                    "read_file",
                    f"{scope}/{op}",
                    "SUCCEEDED",
                    t,
                    t + 0.1,
                    out,
                    t,
                    t + 0.1,
                )
            )
            calls.append(
                (
                    f"{ar}-llm{j}",
                    f"{ar}-call{j}",
                    "local/main",
                    ar,
                    tr,
                    task,
                    "main",
                    scope,
                    "local-echo",
                    "openai_compatible",
                    "conversation",
                    "completed",
                    84000 + j * 200,
                    126 + j,
                    44,
                    summary,
                    t,
                    t + 0.5,
                    t + 0.5,
                )
            )
    for table, cols, payload in (
        ("tasks", "task_id,owner_id,thread_id,conversation_task_id,title,goal,created_at,updated_at", tasks),
        ("task_runs", "task_run_id,task_id,status,created_at,updated_at,metadata_json,closed_at", task_runs),
        (
            "agent_runs",
            "agent_run_id,task_run_id,run_id,role,status,current_attempt_id,current_attempt_generation,created_at,updated_at",
            runs,
        ),
        (
            "agent_attempts",
            "attempt_id,agent_run_id,attempt_generation,status,started_at,ended_at,metadata_json",
            attempts,
        ),
        ("attempt_tool_generations", "attempt_id,high_water", [(x[0], 2) for x in attempts]),
        (
            "runtime_events",
            "event_id,event_type,attempt_id,agent_run_id,task_run_id,payload_json,created_at",
            events,
        ),
        (
            "tool_operations",
            "operation_id,agent_run_id,attempt_id,attempt_generation,tool_operation_generation,operation_type,canonical_scope,status,handler_started_at,settled_at,outcome_json,created_at,updated_at",
            tools,
        ),
        (
            "llm_call_records",
            "record_id,call_id,owner_id,run_id,request_id,task_id,role,thread_id,model,backend,purpose,status,input_tokens,output_tokens,cached_tokens,metadata_json,started_at,finished_at,created_at",
            calls,
        ),
    ):
        conn.executemany(
            f"INSERT INTO {table} ({cols}) VALUES ({','.join('?' for _ in payload[0])})", payload
        )


def make(lab: Path, target: int):
    path = lab / "seed-runtime.db"
    if not (lab / "app").is_dir() or any((lab / "app").iterdir()):
        raise ValueError("the synthetic experiment requires a new empty app directory")
    if path.exists():
        raise FileExistsError(path)
    RuntimeRepository(path)
    now = time.time()
    rows, size = 0, 0
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=4000")
        (page_size,) = conn.execute("PRAGMA page_size").fetchone()
        while size < target:
            with conn:
                bulk(conn, 4096, rows, now)
            rows += 4096
            (count,) = conn.execute("PRAGMA page_count").fetchone()
            size = page_size * count
        full = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if full[0] != 0:
        raise ValueError(f"private seed checkpoint failed: {full}")
    print(
        json.dumps(
            {
                "bytes": path.stat().st_size,
                "main_runs": rows,
                "runtime_events": 3 * rows,
                "operations": 2 * rows,
                "model_calls": 2 * rows,
                "created_only_in": path.name,
                "native_schema": True,
            }
        )
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("lab", type=Path)
    p.add_argument("--bytes", type=int, default=2 * GIB)
    a = p.parse_args()
    lab = a.lab.resolve()
    if any(
        Path(os.environ[k]).resolve() != lab / suffix
        for k, suffix in (("HOME", "home"), ("MY_AGENT_HOME", "app"), ("TMPDIR", "tmp"))
    ):
        raise ValueError("Set HOME, MY_AGENT_HOME and TMPDIR to the new synthetic lab")
    make(lab, a.bytes)
