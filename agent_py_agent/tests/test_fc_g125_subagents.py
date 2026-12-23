"""FC-125 tests: col_*, run_*, cap_* consolidated into owner runtime.db."""

from __future__ import annotations

from contextlib import closing
import json
import multiprocessing
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.guidance import _subagent_workspace_is_empty
from agent_py_agent.agent.collaboration.handoff_board import HandoffBoardService
from agent_py_agent.agent.collaboration.history_index import CollaborationHistoryIndex
from agent_py_agent.agent.collaboration.models import (
    AgentCapability,
    CollaborationCase,
    CollaborationRequest,
)
from agent_py_agent.agent.collaboration.store import CollaborationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.owner_capacity import (
    _CapacityIndex,
    initialize_owner_capacity,
    owner_capacity_dir,
)
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.subagents.services.persistence.service import (
    SubAgentPersistenceService,
)
from agent_py_agent.agent.user_space import kept_files


def _owner_root(tmp_path: Path, name: str = "alice") -> Path:
    root = tmp_path / "owners" / "local" / name
    root.mkdir(parents=True, exist_ok=True)
    return root


def _sample_task(run_id: str, workspace: Path, *, status: str = "RUNNING", root_id: str = "") -> SubAgentTask:
    task_dir = workspace / run_id
    return SubAgentTask(
        id=run_id,
        root_id=root_id or run_id,
        parent_id="",
        owner="alice",
        role="worker",
        goal=f"goal-{run_id}",
        thought="t",
        plan="p",
        status=status,
        created_at=1000.0,
        updated_at=1001.0,
        task_dir=str(task_dir),
        task_workspace_dir=str(task_dir),
        agent_run_workspace_dir=str(task_dir),
    )


def _concurrency_worker(owner_root_str: str, worker_idx: int, err_path_str: str) -> None:
    try:
        with kept_files.writable_process_scope():
            owner_root = Path(owner_root_str)
            collab_root = owner_root / "workspace" / "collaboration"
            ws_root = owner_root / "workspace" / "subagents"
            cap_dir = owner_root / "workspace" / "runtime" / "services" / "subagent_capacity"

            store = CollaborationStore(collab_root)
            idx = SubagentRunIndex(ws_root)
            cap = _CapacityIndex(cap_dir)

            for step in range(5):
                agent_id = f"agent_{worker_idx}_{step}"
                store.register_agent(
                    AgentCapability(
                        agent_id=agent_id,
                        role="reviewer",
                        capabilities=("code",),
                        status="available",
                    )
                )
                run_id = f"run_{worker_idx}_{step}"
                task = _sample_task(run_id, ws_root, status="RUNNING")
                idx.mark_pending(run_id, task=task)
                idx.upsert(task)
                with cap.connect(write=True) as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO cap_occupancy(project, run_id, active, generation, intent, version, intent_pid, intent_at, deleted, tombstone_at) "
                        "VALUES (?, ?, 1, 'uuid:test', NULL, ?, ?, ?, 0, 0.0)",
                        (str(ws_root), run_id, step + 1, os.getpid(), 1000.0 + step),
                    )
    except BaseException as exc:
        import traceback
        Path(err_path_str).write_text(traceback.format_exc(), encoding="utf-8")
        raise


def _crash_worker(owner_root_str: str, mode: str) -> None:
    with kept_files.writable_process_scope():
        owner_root = Path(owner_root_str)
        collab_root = owner_root / "workspace" / "collaboration"
        ws_root = owner_root / "workspace" / "subagents"
        cap_dir = owner_root / "workspace" / "runtime" / "services" / "subagent_capacity"

        store = CollaborationStore(collab_root)
        idx = SubagentRunIndex(ws_root)
        cap = _CapacityIndex(cap_dir)

        if mode == "after_commit":
            store.register_agent(
                AgentCapability(agent_id="native_crash_agent", role="ops", capabilities=("audit",), status="available")
            )
            task = _sample_task("run_crash_committed", ws_root, status="RUNNING")
            idx.mark_pending("run_crash_committed", task=task)
            idx.upsert(task)
            with cap.connect(write=True) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO cap_occupancy(project, run_id, active, generation, intent, version, intent_pid, intent_at, deleted, tombstone_at) "
                    "VALUES (?, 'run_crash_committed', 1, 'uuid:test', '1', 1, ?, 2000.0, 0, 0.0)",
                    (str(ws_root), os.getpid()),
                )
            os._exit(9)
        elif mode == "before_commit":
            with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                conn.execute(
                    "INSERT INTO col_agents(root_key, agent_id, payload, source) VALUES (?, ?, ?, ?)",
                    ("workspace/collaboration", "uncommitted_agent", "{}", "native"),
                )
                os._exit(9)


def test_no_subagents_zero_files_and_zero_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner_root = _owner_root(tmp_path, "idle_user")
    ws_root = owner_root / "workspace" / "subagents"
    collab_root = owner_root / "workspace" / "collaboration"
    cap_dir = owner_root / "workspace" / "runtime" / "services" / "subagent_capacity"

    # Initialize runtime.db as normal owner startup does.
    repo = RuntimeRepository(runtime_db_path(owner_root))
    manager = SimpleNamespace(
        workspace=ws_root,
        owner_home_dir=owner_root,
        runtime_db=repo,
        creation_guard=lambda **_: None,
    )

    collab_store = CollaborationStore(collab_root)
    service = SubAgentPersistenceService(manager, capacity_directory=cap_dir, start_maintenance=True)
    initialize_owner_capacity(service)

    # None of the 3 legacy SQLite files, ledger.json, or .lock files should exist.
    assert not (collab_root / ".history-index.sqlite3").exists()
    assert not (ws_root / ".run-index.sqlite3").exists()
    assert not (cap_dir / "capacity.sqlite3").exists()
    assert not (cap_dir / "ledger.json").exists()
    lock_files = [p for p in owner_root.rglob("*.lock") if p.name != "runtime.db.generation.lock"]
    assert lock_files == [], f"unexpected lock files created when no subagents exist: {lock_files}"

    # Prime empty workspace check once, then verify 0 file/DB calls on steady-state queries.
    assert service.workspace_has_no_subagents(verify_disk=True) is True

    calls: list[str] = []
    orig_connect = sqlite3.connect
    orig_scandir = os.scandir
    orig_lstat = os.lstat

    def tracked_connect(*args, **kwargs):
        calls.append("sqlite3.connect")
        return orig_connect(*args, **kwargs)

    def tracked_scandir(*args, **kwargs):
        calls.append("os.scandir")
        return orig_scandir(*args, **kwargs)

    def tracked_lstat(*args, **kwargs):
        calls.append("os.lstat")
        return orig_lstat(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    monkeypatch.setattr(os, "scandir", tracked_scandir)
    monkeypatch.setattr(os, "lstat", tracked_lstat)

    assert service.list_current_runs_report(statuses=("RUNNING",), tolerate_pending=True).runs == []
    assert service.list_recovery_runs_report(tolerate_pending=True).runs == []
    assert service.root_run_statuses(["root-1"], limit=10) == []
    assert collab_store.agent_capabilities() == []
    assert len(calls) == 0, f"expected 0 file/DB calls when no subagents exist, got {calls}"


def test_collaboration_history_in_runtime_db_and_migration(tmp_path: Path) -> None:
    owner_root = _owner_root(tmp_path, "collab_user")
    collab_root = owner_root / "workspace" / "collaboration"

    # Build a legacy .history-index.sqlite3 directly before opening CollaborationStore.
    collab_root.mkdir(parents=True, exist_ok=True)
    legacy_db = collab_root / ".history-index.sqlite3"
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE agents(agent_id TEXT PRIMARY KEY, payload TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'legacy');
            CREATE TABLE active_agents(agent_id TEXT PRIMARY KEY, load INTEGER NOT NULL);
            CREATE TABLE agent_features(agent_id TEXT NOT NULL, feature TEXT NOT NULL, PRIMARY KEY(agent_id, feature));
            CREATE TABLE cases(case_id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE case_tick_checks(case_id TEXT PRIMARY KEY, next_due REAL, urgent_min REAL, normal_min REAL);
            CREATE TABLE requests(seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, request_id TEXT NOT NULL,
                payload TEXT NOT NULL, eligible INTEGER NOT NULL, priority INTEGER NOT NULL, created REAL NOT NULL,
                UNIQUE(case_id, request_id));
            CREATE TABLE targets(case_id TEXT NOT NULL, request_id TEXT NOT NULL, identity TEXT NOT NULL,
                PRIMARY KEY(case_id, request_id, identity));
            CREATE TABLE responses(case_id TEXT NOT NULL, request_id TEXT NOT NULL, identity TEXT NOT NULL,
                PRIMARY KEY(case_id, request_id, identity));
            CREATE TABLE pending(identity TEXT NOT NULL, case_id TEXT NOT NULL, request_id TEXT NOT NULL,
                priority INTEGER NOT NULL, created REAL NOT NULL, case_created REAL NOT NULL, request_seq INTEGER NOT NULL,
                PRIMARY KEY(identity, case_id, request_id));
            CREATE TABLE dirty(case_id TEXT PRIMARY KEY, published INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE case_files(case_id TEXT PRIMARY KEY, signature TEXT NOT NULL);
            CREATE TABLE case_errors(case_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE inventory(seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL UNIQUE, done INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE meta(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
            CREATE TABLE roster_seen(agent_id TEXT PRIMARY KEY);
            CREATE TABLE handoff_rows(seq INTEGER PRIMARY KEY, case_id TEXT NOT NULL, item_id TEXT NOT NULL,
                state TEXT NOT NULL, actor TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(case_id, item_id));
            CREATE TABLE handoff_routes(scope TEXT NOT NULL, case_id TEXT NOT NULL, seq INTEGER NOT NULL,
                PRIMARY KEY(scope, case_id, seq)) WITHOUT ROWID;
            CREATE TABLE handoff_counts(scope TEXT PRIMARY KEY, n INTEGER NOT NULL);
            CREATE TABLE handoff_sources(case_id TEXT PRIMARY KEY, signature TEXT);
            """
        )
        native_payload = json.dumps(
            AgentCapability(agent_id="native_a", role="lead", capabilities=("review",), status="available").to_dict()
        )
        retired_payload = json.dumps(
            AgentCapability(agent_id="retired_b", role="old", capabilities=("legacy",), status="offline").to_dict()
        )
        conn.execute("INSERT INTO agents VALUES (?, ?, 'native')", ("native_a", native_payload))
        conn.execute("INSERT INTO active_agents VALUES ('native_a', 0)")
        conn.execute("INSERT INTO agent_features VALUES ('native_a', 'review')")
        conn.execute("INSERT INTO agents VALUES (?, ?, 'retired')", ("retired_b", retired_payload))
        conn.execute("INSERT INTO dirty VALUES ('case_dirty_1', 1)")
        conn.execute("INSERT INTO meta VALUES ('complete', 1)")
        conn.execute("INSERT INTO meta VALUES ('handoff_complete', 1)")
        conn.commit()

    # Read-only process without marker reads legacy DB without deleting it.
    with kept_files.writable_process_scope(False):
        ro_store = CollaborationStore(collab_root)
        caps = ro_store.agent_capabilities()
        assert [c.agent_id for c in caps] == ["native_a", "retired_b"]
        assert legacy_db.exists()

    # Writable process imports legacy DB into runtime.db and removes legacy DB.
    store = CollaborationStore(collab_root)
    caps = store.agent_capabilities()
    assert [c.agent_id for c in caps] == ["native_a", "retired_b"]
    assert not legacy_db.exists()

    # Verify rows live in runtime.db col_* tables (including retired & dirty.published).
    with closing(sqlite3.connect(runtime_db_path(owner_root))) as conn:
        row = conn.execute(
            "SELECT source FROM col_agents WHERE agent_id='retired_b'"
        ).fetchone()
        assert row == ("retired",)
        dirty_row = conn.execute(
            "SELECT published FROM col_dirty WHERE case_id='case_dirty_1'"
        ).fetchone()
        assert dirty_row == (1,)

    # Handoff board operations work on runtime.db without recreating .history-index.sqlite3.
    case = store.open_case(
        {
            "task_id": "task_1",
            "thread_id": "thread_1",
            "title": "verify handoff",
            "created_by": "native_a",
        }
    )
    board = HandoffBoardService(store)
    item = board.publish_item(
        case_id=case.case_id,
        request_id="req_1",
        responsible_actor="native_a",
        frozen_input_version="v1",
    )
    listed = board.list_items(case_id=case.case_id)
    assert listed["total_count"] == 1
    assert listed["items"][0]["item_id"] == item.item_id
    assert not legacy_db.exists()

    # 1208 export produces readable .history-index.sqlite3.
    from agent_py_agent.agent.user_space.fr_export_fc_b import export_collaboration_history_index

    export_dir = tmp_path / "export_1208_b"
    exported = export_collaboration_history_index(owner_root, export_dir)
    assert exported
    exported_db = export_dir / "workspace" / "collaboration" / ".history-index.sqlite3"
    assert exported_db.is_file()
    with closing(sqlite3.connect(exported_db)) as conn:
        assert conn.execute("SELECT source FROM agents WHERE agent_id='retired_b'").fetchone() == ("retired",)
        assert conn.execute("SELECT published FROM dirty WHERE case_id='case_dirty_1'").fetchone() == (1,)


def test_subagent_run_index_multi_workspace_migration_and_export(tmp_path: Path) -> None:
    owner_root = _owner_root(tmp_path, "subagent_user")
    ws_a = owner_root / "workspace" / "proj_a" / "subagents"
    ws_b = owner_root / "workspace" / "proj_b" / "subagents"
    ws_a.mkdir(parents=True, exist_ok=True)
    ws_b.mkdir(parents=True, exist_ok=True)

    # Create a legacy .run-index.sqlite3 in ws_a with unique obligations.
    legacy_db = ws_a / ".run-index.sqlite3"
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE runs(run_id TEXT PRIMARY KEY, active INTEGER NOT NULL, audit_epoch INTEGER NOT NULL DEFAULT 0,
                updated REAL NOT NULL, pending INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE membership(scope_id TEXT NOT NULL, kind TEXT NOT NULL, run_id TEXT NOT NULL,
                PRIMARY KEY(scope_id, kind, run_id));
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE run_lookup(run_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, cover_open INTEGER NOT NULL);
            CREATE TABLE system_names(run_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, depth INTEGER NOT NULL, ordinal TEXT NOT NULL);
            CREATE TABLE reusable(kind TEXT NOT NULL, identity TEXT NOT NULL, parent_id TEXT NOT NULL, root_id TEXT NOT NULL,
                role TEXT NOT NULL, write_roots TEXT NOT NULL, display_identity TEXT NOT NULL, run_id TEXT NOT NULL,
                updated REAL NOT NULL, PRIMARY KEY(kind, run_id));
            CREATE TABLE inventory(seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL UNIQUE, done INTEGER NOT NULL DEFAULT 0,
                error_type TEXT NOT NULL DEFAULT '');
            CREATE TABLE pending_commits(run_id TEXT PRIMARY KEY, recovery TEXT, was_published INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE run_skills(run_id TEXT PRIMARY KEY, digest TEXT NOT NULL);
            CREATE TABLE capacity_outbox(run_id TEXT PRIMARY KEY, version INTEGER NOT NULL, active INTEGER NOT NULL);
            CREATE TABLE stop_obligations(scope_id TEXT NOT NULL, kind TEXT NOT NULL, run_id TEXT NOT NULL,
                stop_open INTEGER NOT NULL, stop_exit_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(scope_id, kind, run_id));
            CREATE TABLE stop_index_backfill(id INTEGER PRIMARY KEY CHECK(id=1), after_run_id TEXT NOT NULL DEFAULT '',
                had_errors INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE stop_dirty_runs(run_id TEXT PRIMARY KEY, dirty_rev INTEGER NOT NULL);
            CREATE TABLE owner_capacity_binding(id INTEGER PRIMARY KEY CHECK(id=1), directory TEXT NOT NULL);
            CREATE TABLE creation_root_retirement(task_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_epoch INTEGER NOT NULL,
                store_root TEXT NOT NULL, due REAL NOT NULL);
            """
        )
        conn.execute("INSERT INTO runs VALUES ('run_leg_1', 1, 7, 1234.0, 0)")
        conn.execute("INSERT INTO runs VALUES ('run_pend_1', 1, 7, 1235.0, 1)")
        conn.execute("INSERT INTO pending_commits VALUES ('run_pend_1', '{}', 1)")
        conn.execute("INSERT INTO capacity_outbox VALUES ('run_leg_1', 3, 1)")
        conn.execute("INSERT INTO stop_obligations VALUES ('scope_1', 'root', 'run_leg_1', 1, 0)")
        conn.execute("INSERT INTO run_skills VALUES ('run_leg_1', 'sha256:abc')")
        conn.execute("INSERT INTO meta VALUES ('complete', '1')")
        conn.execute("INSERT INTO meta VALUES ('inventory_ready', '1')")
        conn.execute("INSERT INTO meta VALUES ('stop_index_complete', '1')")
        conn.commit()

    idx_a = SubagentRunIndex(ws_a)
    assert idx_a.pending_record("run_pend_1") == ("run_pend_1", "{}", 1)
    assert not legacy_db.exists()

    # Multi-workspace isolation under same owner.
    idx_b = SubagentRunIndex(ws_b)
    task_b = _sample_task("run_b_1", ws_b, status="RUNNING")
    idx_b.mark_pending("run_b_1", task=task_b)
    idx_b.upsert(task_b)
    assert not (ws_b / ".run-index.sqlite3").exists()
    assert idx_b.pending_record("run_pend_1") is None

    with closing(sqlite3.connect(runtime_db_path(owner_root))) as conn:
        assert conn.execute("SELECT audit_epoch FROM run_runs WHERE run_id='run_leg_1'").fetchone() == (7,)
        assert conn.execute("SELECT stop_open FROM run_stop_obligations WHERE run_id='run_leg_1'").fetchone() == (1,)
        assert conn.execute("SELECT version, active FROM run_capacity_outbox WHERE run_id='run_leg_1'").fetchone() == (3, 1)

    # 1208 export produces readable .run-index.sqlite3.
    from agent_py_agent.agent.user_space.fr_export_fc_c import export_subagent_run_index

    export_dir = tmp_path / "export_1208_run"
    exported = export_subagent_run_index(owner_root, export_dir)
    assert len(exported) == 2
    exported_a = export_dir / "workspace" / "proj_a" / "subagents" / ".run-index.sqlite3"
    with closing(sqlite3.connect(exported_a)) as conn:
        assert conn.execute("SELECT audit_epoch FROM runs WHERE run_id='run_leg_1'").fetchone() == (7,)
        assert conn.execute("SELECT stop_open FROM stop_obligations WHERE run_id='run_leg_1'").fetchone() == (1,)
        assert conn.execute("SELECT version FROM capacity_outbox WHERE run_id='run_leg_1'").fetchone() == (3,)


def test_owner_capacity_in_runtime_db_migration_and_export(tmp_path: Path) -> None:
    owner_root = _owner_root(tmp_path, "cap_user")
    cap_dir = owner_root / "workspace" / "runtime" / "services" / "subagent_capacity"
    cap_dir.mkdir(parents=True, exist_ok=True)
    ws_path = owner_root / "workspace" / "subagents"

    # Populate legacy capacity.sqlite3 + ledger.json.
    legacy_db = cap_dir / "capacity.sqlite3"
    legacy_ledger = cap_dir / "ledger.json"
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE projects(path TEXT PRIMARY KEY, generation TEXT NOT NULL DEFAULT '', complete INTEGER NOT NULL DEFAULT 0,
                after_run TEXT NOT NULL DEFAULT '', retirement_registered INTEGER NOT NULL DEFAULT 0, issue TEXT NOT NULL DEFAULT '',
                capacity_slots INTEGER NOT NULL DEFAULT 0, capacity_seeded INTEGER NOT NULL DEFAULT 0,
                inventory_after TEXT NOT NULL DEFAULT '', inventory_slots INTEGER NOT NULL DEFAULT 0,
                inventory_complete_basis TEXT NOT NULL DEFAULT '', prune_epoch INTEGER NOT NULL DEFAULT 0,
                pruned_version_floor INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE occupancy(project TEXT NOT NULL, run_id TEXT NOT NULL, active INTEGER NOT NULL,
                generation INTEGER NOT NULL, intent INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
                intent_pid INTEGER NOT NULL DEFAULT 0, intent_at REAL NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0,
                tombstone_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(project, run_id));
            CREATE TABLE active_total(value INTEGER NOT NULL);
            CREATE TABLE residual_total(value INTEGER NOT NULL);
            CREATE TABLE coverage(only_row INTEGER PRIMARY KEY CHECK(only_row=1), complete INTEGER NOT NULL,
                verified_after TEXT NOT NULL DEFAULT '', discovery_generation TEXT NOT NULL DEFAULT '',
                discovery_cursor TEXT NOT NULL DEFAULT '');
            CREATE TABLE maintenance_progress(only_row INTEGER PRIMARY KEY CHECK(only_row=1),
                after_project TEXT NOT NULL DEFAULT '', retry_pass INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )
        conn.execute("INSERT INTO projects(path, complete, pruned_version_floor) VALUES (?, 1, 5)", (str(ws_path),))
        conn.execute(
            "INSERT INTO occupancy VALUES (?, 'run_intent_1', 1, 1, 1, 9, 12345, 500.0, 0, 0.0)",
            (str(ws_path),),
        )
        conn.execute("INSERT INTO active_total VALUES (1)")
        conn.execute("INSERT INTO residual_total VALUES (0)")
        conn.execute("INSERT INTO coverage VALUES (1, 1, '', '', '')")
        conn.execute("INSERT INTO maintenance_progress VALUES (1, '', 0)")
        conn.commit()
    legacy_ledger.write_text(
        json.dumps({
            "schema": 1,
            "workspaces": [str(ws_path)],
            "reservations": {
                "res_1": {
                    "workspace": str(ws_path),
                    "count": 1,
                    "expires_at": 9999999999.0,
                    "run_ids": ["run_intent_1"],
                }
            },
            "reclaim_after": "run_intent_1",
        }),
        encoding="utf-8",
    )

    cap = _CapacityIndex(cap_dir)
    with cap.committed() as conn:
        assert conn.execute("SELECT value FROM cap_active_total").fetchone()[0] == 1
    assert not legacy_db.exists()
    assert not legacy_ledger.exists()

    with closing(sqlite3.connect(runtime_db_path(owner_root))) as conn:
        row = conn.execute(
            "SELECT intent, version, intent_pid FROM cap_occupancy WHERE run_id='run_intent_1'"
        ).fetchone()
        assert row == ("1", 9, 12345)
        ledger_row = conn.execute("SELECT payload FROM cap_ledger WHERE only_row=1").fetchone()
        assert ledger_row is not None
        parsed_ledger = json.loads(ledger_row[0])
        assert "res_1" in parsed_ledger["reservations"]
        assert parsed_ledger["reclaim_after"] == "run_intent_1"

    # 1208 export restores capacity.sqlite3 and ledger.json.
    from agent_py_agent.agent.user_space.fr_export_fc_c import export_owner_capacity

    export_dir = tmp_path / "export_1208_cap"
    exported = export_owner_capacity(owner_root, export_dir)
    assert exported
    exp_db = export_dir / "workspace" / "runtime" / "services" / "subagent_capacity" / "capacity.sqlite3"
    exp_ledger = export_dir / "workspace" / "runtime" / "services" / "subagent_capacity" / "ledger.json"
    assert exp_db.is_file()
    assert exp_ledger.is_file()
    with closing(sqlite3.connect(exp_db)) as conn:
        assert conn.execute("SELECT intent, version FROM occupancy WHERE run_id='run_intent_1'").fetchone() == ("1", 9)
    exp_parsed = json.loads(exp_ledger.read_text(encoding="utf-8"))
    assert "res_1" in exp_parsed["reservations"]
    assert exp_parsed["reclaim_after"] == "run_intent_1"


def test_crash_and_two_process_concurrency(tmp_path: Path) -> None:
    owner_root = _owner_root(tmp_path, "crash_user")
    RuntimeRepository(runtime_db_path(owner_root))

    ctx = multiprocessing.get_context("spawn")

    # Crash before commit -> rolled back, zero partial rows.
    p_before = ctx.Process(target=_crash_worker, args=(str(owner_root), "before_commit"))
    p_before.start()
    p_before.join(timeout=30)
    assert p_before.exitcode == 9
    with closing(sqlite3.connect(runtime_db_path(owner_root))) as conn:
        assert conn.execute("SELECT 1 FROM col_agents WHERE agent_id='uncommitted_agent'").fetchone() is None

    # Crash after commit -> durable rows preserved.
    p_after = ctx.Process(target=_crash_worker, args=(str(owner_root), "after_commit"))
    p_after.start()
    p_after.join(timeout=30)
    assert p_after.exitcode == 9
    with closing(sqlite3.connect(runtime_db_path(owner_root))) as conn:
        assert conn.execute("SELECT 1 FROM col_agents WHERE agent_id='native_crash_agent'").fetchone() == (1,)
        assert conn.execute("SELECT 1 FROM run_runs WHERE run_id='run_crash_committed'").fetchone() == (1,)
        assert conn.execute("SELECT intent FROM cap_occupancy WHERE run_id='run_crash_committed'").fetchone() == ("1",)

    # Two processes concurrently writing to col_*, run_*, cap_* in the same runtime.db.
    conc_root = _owner_root(tmp_path, "conc_user")
    RuntimeRepository(runtime_db_path(conc_root))
    err1 = tmp_path / "err1.txt"
    err2 = tmp_path / "err2.txt"
    p1 = ctx.Process(target=_concurrency_worker, args=(str(conc_root), 1, str(err1)))
    p2 = ctx.Process(target=_concurrency_worker, args=(str(conc_root), 2, str(err2)))
    p1.start()
    p2.start()
    p1.join(timeout=60)
    p2.join(timeout=60)
    assert p1.exitcode == 0, err1.read_text(encoding="utf-8") if err1.exists() else "p1 failed"
    assert p2.exitcode == 0, err2.read_text(encoding="utf-8") if err2.exists() else "p2 failed"

    with closing(sqlite3.connect(runtime_db_path(conc_root))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM col_agents").fetchone() == (10,)
        assert conn.execute("SELECT COUNT(*) FROM run_runs").fetchone() == (10,)
        assert conn.execute("SELECT COUNT(*) FROM cap_occupancy WHERE active=1").fetchone() == (10,)
