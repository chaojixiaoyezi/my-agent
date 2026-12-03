from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db.schema import RuntimeSchemaMixin
from scripts import run_channel_e2e_group, run_r1_02_gate, run_r1_gate


def test_harnesses_read_the_same_runtime_ledger_evidence():
    main_run_id = "root'run"
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        RuntimeSchemaMixin()._install_runtime_schema(conn)
        conn.row_factory = None
        conn.executemany(
            "INSERT INTO agent_runs (agent_run_id, task_run_id, parent_agent_run_id, "
            "delegation_id, role, status, created_at, updated_at) "
            "VALUES (?, 'task', ?, ?, ?, 'finished', ?, 20)",
            [
                ("child", main_run_id, "delegation", "worker", 12),
                (main_run_id, "", "", "root", 10),
                ("old", "", "", "root", 9),
            ],
        )
        conn.executemany(
            "INSERT INTO tool_operations (operation_id, agent_run_id, attempt_id, "
            "attempt_generation, tool_operation_generation, operation_type, canonical_scope, "
            "status, outcome_json, created_at, updated_at) "
            "VALUES (?, ?, 'attempt', 1, ?, 'read_file', 'scope', ?, ?, ?, 20)",
            [
                ("later", "child", 1, "FAILED", "bad-json", 15),
                ("first", main_run_id, 1, "SUCCEEDED", '{"ok": true}', 11),
                ("empty", main_run_id, 2, "CANCELLED", "", 13),
                ("unrelated", "old", 1, "SUCCEEDED", "{}", 14),
            ],
        )
        conn.executemany(
            "INSERT INTO runtime_events (event_id, agent_run_id, attempt_id, "
            "event_type, payload_json, created_at) VALUES (?, ?, 'attempt', ?, ?, ?)",
            [
                ("completion-1", main_run_id, "agent_run.completed", '{"order": 1}', 18),
                ("start", "child", "agent_run.started", "{}", 13),
                ("completion-2", main_run_id, "agent_run.completed", '{"order": 2}', 17),
                ("old-completion", "old", "agent_run.completed", "{}", 18),
            ],
        )
        conn.commit()
        conn.execute("PRAGMA query_only=ON")

        for harness in (run_channel_e2e_group, run_r1_02_gate, run_r1_gate):
            assert harness._runs_since(conn, 13) == []
            runs = harness._runs_since(conn, 10)
            run_ids = [run["agent_run_id"] for run in runs]
            assert run_ids == [main_run_id, "child"]
            assert runs[1] == {
                "agent_run_id": "child",
                "task_run_id": "task",
                "parent_agent_run_id": main_run_id,
                "delegation_id": "delegation",
                "role": "worker",
                "status": "finished",
                "created_at": 12,
            }
            assert harness._tool_ops(conn, []) == []
            operations = harness._tool_ops(conn, run_ids)
            assert [operation["operation_id"] for operation in operations] == [
                "first", "empty", "later",
            ]
            assert operations[0] == {
                "operation_id": "first",
                "agent_run_id": main_run_id,
                "attempt_id": "attempt",
                "operation_type": "read_file",
                "canonical_scope": "scope",
                "status": "SUCCEEDED",
                "outcome_json": '{"ok": true}',
                "created_at": 11,
                "outcome": {"ok": True},
            }
            assert [operation["outcome"] for operation in operations[1:]] == [
                {}, {"_parse_error": True},
            ]
            assert harness._completed_run_events(conn, []) == {}
            assert harness._completed_run_events(conn, runs) == {
                main_run_id: [
                    {"event_type": "agent_run.completed", "payload_json": '{"order": 1}'},
                    {"event_type": "agent_run.completed", "payload_json": '{"order": 2}'},
                ],
                "child": [],
            }


@pytest.mark.parametrize("script", ["run_channel_e2e_group", "run_r1_02_gate", "run_r1_gate"])
def test_harness_direct_script_help_uses_repository_imports(script, tmp_path):
    script_path = Path(__file__).resolve().parents[2] / "scripts" / f"{script}.py"
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, str(script_path), "--help"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert "--output-root" in result.stdout
