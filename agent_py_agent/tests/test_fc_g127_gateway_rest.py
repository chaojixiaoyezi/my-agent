"""127-fc-gateway-rest: 验证 11(owner_activity)、12(status_request_counts)、10(terminal-segments) 迁入 gateway_state.sqlite3。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts.http_handlers import (
    _StatusRequestCounts,
    export_status_counts_to_legacy,
)
from agent_py_agent.agent.gateway_parts.paths import GatewayPaths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.read_views import ViewSnapshot
from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
    _ROW,
    _segment_index,
    export_terminal_segments_to_legacy,
    gateway_terminal_packing_policy,
    start_gateway_terminal_packing,
)
from agent_py_agent.agent.owner_activity_index import (
    OrphanJournalReader,
    OwnerActivityIndex,
    _note_orphan_journal,
    export_owner_activity_to_legacy,
    next_hint_revision,
    register_gateway_root_for_home,
)
from agent_py_agent.agent.user_space import kept_files


def _make_gateway_paths(root: Path) -> GatewayPaths:
    paths = gateway_paths_from_root(root)
    for folder in (paths.root, paths.inbox, paths.processing, paths.terminal, paths.responses, paths.done, paths.failed):
        folder.mkdir(parents=True, exist_ok=True)
    return paths


def _snapshot_tree(root: Path) -> set[str]:
    result = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.endswith(("-wal", "-shm", "-journal")):
                continue
            result.add(os.path.relpath(os.path.join(dirpath, name), root))
    return result


def test_all_three_stores_zero_new_files_and_locks_on_hot_writes(tmp_path: Path):
    home_root = tmp_path / "home"
    gw_root = tmp_path / "gateway"
    home_root.mkdir()
    paths = _make_gateway_paths(gw_root)

    # 11: owner_activity + orphan journal
    register_gateway_root_for_home(home_root, gw_root)
    idx = OwnerActivityIndex(gw_root / "gateway_state.sqlite3", legacy_path=home_root / "global_index" / "owner_activity.sqlite3")
    reader = OrphanJournalReader(home_root, gateway_root=gw_root)
    owner = ("feishu", "users", "u_hot_1")
    rev1 = next_hint_revision()
    idx.note_activity(owner, 100.0)
    idx.note_deadline(owner, "runtime_wake", 200.0, revision=rev1)
    _note_orphan_journal(home_root, "feishu/users/u_hot_1")

    # 12: status_request_counts
    counts_view = _StatusRequestCounts(paths)
    scope = str(paths.root)
    snap, meta = counts_view.read(scope, counts_view.build, stamp=counts_view.stamp, wait_fresh_seconds=1.0)
    assert snap is not None and meta["state"] == "ready"
    counts_view.maintain(limit=4)

    # 10: terminal-segments
    with _segment_index(paths, write=True) as db, db:
        db.execute("INSERT OR IGNORE INTO gw_seg_policy VALUES(1, ?, ?)", ("day", 50 * 1024 * 1024))

    before_files = _snapshot_tree(tmp_path)

    # Hot-path writes across all 3 stores
    idx.note_activity(owner, 101.0)
    idx.note_activity(owner, 100.0)  # unchanged/older -> no-op
    idx.note_deadline(owner, "runtime_wake", 210.0, revision=next_hint_revision())
    idx.note_facts_page([(owner, False, False)], revision=next_hint_revision())
    _note_orphan_journal(home_root, "feishu/users/u_hot_1")
    rows = reader.read(0)
    assert rows and rows[-1][0] == "feishu/users/u_hot_1"
    reader.clear(rows[-1][0], rows[-1][1])

    counts_view._export(
        scope,
        ViewSnapshot(
            encoded=json.dumps({"pending": 1, "processing": 2}).encode("utf-8"),
            owner="",
            generation=2,
            applied_seq=2,
            published_at=time.time(),
            built_monotonic=time.monotonic(),
            published_monotonic=time.monotonic(),
            coverage="complete",
        ),
    )

    with _segment_index(paths, write=True) as db, db:
        db.execute("INSERT OR REPLACE INTO gw_seg_scan VALUES(1, ?)", (json.dumps({"seed_after": None}),))

    after_files = _snapshot_tree(tmp_path)
    assert after_files == before_files
    assert not (home_root / "global_index" / "owner_activity.sqlite3").exists()
    assert not (gw_root / "read_views" / "status_request_counts").exists()
    assert not (gw_root / "archive" / "terminal-segments.sqlite3").exists()
    assert not any(f.endswith((".lock", ".tmp")) for f in after_files)
    counts_view.close()


def test_combined_os_calls_under_budget_on_warm_hot_path(tmp_path: Path):
    home_root = tmp_path / "home"
    gw_root = tmp_path / "gateway"
    home_root.mkdir()
    paths = _make_gateway_paths(gw_root)

    register_gateway_root_for_home(home_root, gw_root)
    idx = OwnerActivityIndex(gw_root / "gateway_state.sqlite3")
    reader = OrphanJournalReader(home_root, gateway_root=gw_root)
    owner = ("feishu", "users", "u_budget")
    rev = next_hint_revision()
    idx.note_activity(owner, 500.0)
    idx.note_deadline(owner, "scheduler_due", 600.0, revision=rev)
    _note_orphan_journal(home_root, "feishu/users/u_budget")
    _ = reader.last_seq()

    counts_view = _StatusRequestCounts(paths)
    scope = str(paths.root)
    snap = ViewSnapshot(
        encoded=json.dumps({"pending": 0, "processing": 0}).encode("utf-8"),
        owner="",
        generation=1,
        applied_seq=1,
        published_at=time.time(),
        built_monotonic=time.monotonic(),
        published_monotonic=time.monotonic(),
        coverage="complete",
    )
    assert counts_view._export(scope, snap)

    with _segment_index(paths, write=True) as db, db:
        db.execute("INSERT OR IGNORE INTO gw_seg_policy VALUES(1, ?, ?)", ("day", 50 * 1024 * 1024))
    with _segment_index(paths, write=False) as db:
        assert db is not None

    watched = {"os.stat", "os.lstat", "open", "os.open", "os.replace", "os.scandir", "os.mkdir", "os.unlink", "sqlite3.connect"}
    captured: list[str] = []
    active = False

    def hook(event, _args):
        if active and event in watched:
            captured.append(event)

    sys.addaudithook(hook)
    active = True
    try:
        # 11: unchanged no-op + changed write + read + cached identity + orphan read
        idx.note_activity(owner, 500.0)
        idx.note_activity(owner, 501.0)
        idx.note_deadline(owner, "scheduler_due", 600.0, revision=rev)
        _ = idx.due_owners("scheduler_due", now=700.0, limit=8)
        _ = idx.wake_database_identity()
        _ = reader.last_seq()
        # 12: unchanged export no-op
        assert counts_view._export(scope, snap)
        # 10: warm read lookup
        with _segment_index(paths, write=False) as db:
            _ = db.execute("SELECT period,max_bytes FROM gw_seg_policy WHERE id=1").fetchone()
    finally:
        active = False

    assert len(captured) <= 10, f"expected <= 10 OS calls, got {len(captured)}: {captured}"
    counts_view.close()


def test_status_counts_cold_read_purity_and_restart_seed(tmp_path: Path):
    gw_root = tmp_path / "gw_cold"
    paths = _make_gateway_paths(gw_root)
    db_path = kept_files.db_path_for_root(gw_root, "gateway")
    assert not db_path.exists()

    # Cold read must NOT create gateway_state.sqlite3
    cold_view = _StatusRequestCounts(paths)
    scope = str(paths.root)
    entry = cold_view._scope(scope, cold_view.build, cold_view.stamp)
    assert entry is not None
    assert not db_path.exists()
    cold_view.close()

    # Persist complete snapshot, never persist partial
    writer_view = _StatusRequestCounts(paths)
    partial_snap = ViewSnapshot(
        encoded=json.dumps({"pending": 9, "processing": 9}).encode("utf-8"),
        owner="",
        generation=1,
        applied_seq=1,
        published_at=time.time(),
        built_monotonic=time.monotonic(),
        published_monotonic=time.monotonic(),
        coverage="partial",
    )
    assert writer_view._export(scope, partial_snap)
    assert not db_path.exists()

    complete_snap = ViewSnapshot(
        encoded=json.dumps({"pending": 3, "processing": 1}).encode("utf-8"),
        owner="",
        generation=2,
        applied_seq=2,
        published_at=time.time(),
        built_monotonic=time.monotonic(),
        published_monotonic=time.monotonic(),
        coverage="complete",
    )
    assert writer_view._export(scope, complete_snap)
    assert db_path.exists()
    writer_view.close()

    # Restarted view seeds from gw_status_counts and keeps snapshot stale until real builder runs
    restarted = _StatusRequestCounts(paths)
    seeded_entry = restarted._scope(scope, restarted.build, restarted.stamp)
    assert seeded_entry is not None and seeded_entry.snapshot is not None
    assert seeded_entry.snapshot.data == {"pending": 3, "processing": 1}
    assert restarted._stale(seeded_entry, seeded_entry.snapshot) is True
    restarted.close()


def test_crash_recovery_before_and_after_commit_for_migrations(tmp_path: Path):
    home_root = tmp_path / "home"
    gw_root = tmp_path / "gateway"
    home_root.mkdir()
    paths = _make_gateway_paths(gw_root)

    # --- 11: owner_activity legacy migration idempotency (crash after commit, before unlink) ---
    legacy_act = home_root / "global_index" / "owner_activity.sqlite3"
    legacy_idx = OwnerActivityIndex(legacy_act)
    owner = ("feishu", "users", "u_crash")
    rev = next_hint_revision()
    legacy_idx.note_activity(owner, 1234.5)
    legacy_idx.note_deadline(owner, "runtime_wake", 2345.0, revision=rev)
    legacy_bytes = legacy_act.read_bytes()

    # First migration commits to gateway_state.sqlite3 and unlinks legacy
    gw_idx = OwnerActivityIndex(gw_root / "gateway_state.sqlite3", legacy_path=legacy_act)
    assert not legacy_act.exists()
    row = gw_idx.row(owner)
    assert row is not None and row["last_activity_at"] == 1234.5 and row["next_wake_at"] == 2345.0

    # Simulate crash AFTER commit BEFORE unlink: restore legacy file and reopen -> idempotent, no duplicates
    legacy_act.parent.mkdir(parents=True, exist_ok=True)
    legacy_act.write_bytes(legacy_bytes)
    gw_idx2 = OwnerActivityIndex(gw_root / "gateway_state.sqlite3", legacy_path=legacy_act)
    assert not legacy_act.exists()
    row2 = gw_idx2.row(owner)
    assert row2 is not None and row2["last_activity_at"] == 1234.5 and row2["next_wake_at"] == 2345.0

    # --- 10: terminal-segments legacy migration idempotency (crash after commit, before unlink) ---
    legacy_seg = gw_root / "archive" / "terminal-segments.sqlite3"
    legacy_seg.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(legacy_seg)) as conn:
        conn.execute(
            "CREATE TABLE files(directory TEXT,name TEXT,segment TEXT,offset INTEGER,length INTEGER,"
            "sha256 TEXT,original_relpath TEXT,packed_at REAL,is_legacy INTEGER,PRIMARY KEY(directory,name)) WITHOUT ROWID"
        )
        conn.execute("CREATE TABLE tails(bucket TEXT PRIMARY KEY,segment TEXT,size INTEGER)")
        conn.execute("CREATE TABLE scan(id INTEGER PRIMARY KEY,state TEXT)")
        conn.execute("CREATE TABLE policy(id INTEGER PRIMARY KEY,period TEXT,max_bytes INTEGER)")
        conn.execute("CREATE TABLE terminal_cohort(name TEXT PRIMARY KEY,completed_at REAL NOT NULL,stream_only INTEGER NOT NULL)")
        conn.execute(
            "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)",
            ("requests/terminal", "req1.json", "day-2026-12-23-" + "a" * 32 + ".jsonl", 0, 120,
             "b" * 64, "requests/terminal/req1.json", 1700000000.0, 0),
        )
        conn.execute("INSERT INTO policy VALUES(1, 'day', 52428800)")
        conn.execute("INSERT INTO scan VALUES(1, '{\"seed_after\":null}')")
        conn.execute("PRAGMA user_version=2")
    legacy_seg_bytes = legacy_seg.read_bytes()

    with _segment_index(paths, write=False) as db:
        assert db is not None
        found = db.execute(_ROW, ("requests/terminal", "req1.json")).fetchone()
        assert found is not None and found[3] == "b" * 64
    assert not legacy_seg.exists()

    # Simulate crash AFTER commit BEFORE unlink: restore legacy_seg and re-read -> idempotent
    legacy_seg.write_bytes(legacy_seg_bytes)
    with _segment_index(paths, write=False) as db:
        assert db is not None
        found2 = db.execute(_ROW, ("requests/terminal", "req1.json")).fetchone()
        assert found2 == found
    assert not legacy_seg.exists()


def test_rollback_export_to_legacy_and_1208_readback(tmp_path: Path):
    home_root = tmp_path / "home"
    gw_root = tmp_path / "gateway"
    home_root.mkdir()
    paths = _make_gateway_paths(gw_root)

    # Populate all 3 stores in gateway_state.sqlite3
    register_gateway_root_for_home(home_root, gw_root)
    idx = OwnerActivityIndex(gw_root / "gateway_state.sqlite3")
    owner = ("feishu", "users", "u_rollback")
    rev = next_hint_revision()
    idx.note_activity(owner, 999.0)
    idx.note_deadline(owner, "runtime_wake", 1234.0, revision=rev)
    _note_orphan_journal(home_root, "feishu/users/u_rollback")

    counts_view = _StatusRequestCounts(paths)
    scope = str(paths.root)
    counts_view._export(
        scope,
        ViewSnapshot(
            encoded=json.dumps({"pending": 4, "processing": 2}).encode("utf-8"),
            owner="",
            generation=5,
            applied_seq=5,
            published_at=1700000100.0,
            built_monotonic=time.monotonic(),
            published_monotonic=time.monotonic(),
            coverage="complete",
        ),
    )
    counts_view.close()

    with _segment_index(paths, write=True) as db, db:
        db.execute("INSERT OR REPLACE INTO gw_seg_policy VALUES(1, 'day', 52428800)")
        db.execute(
            "INSERT OR REPLACE INTO gw_seg_files VALUES(?,?,?,?,?,?,?,?,?)",
            ("requests/terminal", "rb1.json", "day-2026-12-23-" + "c" * 32 + ".jsonl", 0, 88,
             "d" * 64, "requests/terminal/rb1.json", 1700000200.0, 0),
        )

    # Export all 3 back to legacy formats
    legacy_act = home_root / "global_index" / "owner_activity.sqlite3"
    assert export_owner_activity_to_legacy(gw_root, legacy_act) == 1
    assert export_status_counts_to_legacy(paths) == 1
    assert export_terminal_segments_to_legacy(paths) == 1

    # Verify legacy readback with standard legacy readers
    legacy_idx = OwnerActivityIndex(legacy_act)
    rb_row = legacy_idx.row(owner)
    assert rb_row is not None and rb_row["last_activity_at"] == 999.0 and rb_row["next_wake_at"] == 1234.0

    legacy_export_files = list((gw_root / "read_views" / "status_request_counts").glob("*.json"))
    assert len(legacy_export_files) == 1
    payload = json.loads(legacy_export_files[0].read_text(encoding="utf-8"))
    assert payload["data"] == {"pending": 4, "processing": 2} and payload["state"] == "ready"

    legacy_seg = gw_root / "archive" / "terminal-segments.sqlite3"
    with sqlite3.connect(str(legacy_seg)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (2,)
        assert conn.execute("SELECT sha256 FROM files WHERE directory='requests/terminal' AND name='rb1.json'").fetchone() == ("d" * 64,)
        assert conn.execute("SELECT period, max_bytes FROM policy WHERE id=1").fetchone() == ("day", 52428800)

    # If 1208 source exists on host, also verify 1208 code reads back the exported owner_activity DB directly
    src_1208 = Path("/private/tmp/xh/1208src")
    if src_1208.is_dir():
        probe = (
            "import sys; sys.path.insert(0, %r); "
            "from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex; "
            "r = OwnerActivityIndex(%r).row(('feishu', 'users', 'u_rollback')); "
            "assert r and r['last_activity_at'] == 999.0 and r['next_wake_at'] == 1234.0"
        ) % (str(src_1208), str(legacy_act))
        proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"1208 readback failed: {proc.stderr}"


def test_two_process_concurrent_writes_all_three_stores(tmp_path: Path):
    gw_root = tmp_path / "gw_mp"
    paths = _make_gateway_paths(gw_root)
    # Initialize schema before spawning concurrent writers
    idx = OwnerActivityIndex(gw_root / "gateway_state.sqlite3")
    with _segment_index(paths, write=True) as db, db:
        db.execute("INSERT OR IGNORE INTO gw_seg_policy VALUES(1, 'day', 52428800)")

    worker_code = """
import json, sys, time
from pathlib import Path
from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex, next_hint_revision
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.http_handlers import _StatusRequestCounts
from agent_py_agent.agent.gateway_parts.read_views import ViewSnapshot
from agent_py_agent.agent.gateway_parts.runtime_file_retention import _segment_index

gw_root = Path(sys.argv[1])
wid = int(sys.argv[2])
paths = gateway_paths_from_root(gw_root)
idx = OwnerActivityIndex(gw_root / "gateway_state.sqlite3")
counts = _StatusRequestCounts(paths)

for i in range(15):
    owner = ("feishu", "users", f"w{wid}_u{i}")
    idx.note_activity(owner, float(1000 + wid * 100 + i))
    idx.note_deadline(owner, "runtime_wake", float(2000 + i), revision=next_hint_revision() + wid * 1000000)
    snap = ViewSnapshot(
        encoded=json.dumps({"pending": wid, "processing": i}).encode("utf-8"),
        owner="", generation=i + 1, applied_seq=i + 1,
        published_at=time.time(), built_monotonic=time.monotonic(), published_monotonic=time.monotonic(),
        coverage="complete",
    )
    assert counts._export(f"scope_{wid}", snap)
    with _segment_index(paths, write=True) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO gw_seg_files VALUES(?,?,?,?,?,?,?,?,?)",
            ("requests/terminal", f"w{wid}_{i}.json", "day-2026-12-23-" + "e" * 32 + ".jsonl",
             i * 100, 90, "f" * 64, f"requests/terminal/w{wid}_{i}.json", 1700000000.0 + i, 0),
        )
counts.close()
"""
    repo_root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": repo_root}
    p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(gw_root), "1"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(gw_root), "2"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out1, err1 = p1.communicate(timeout=60)
    out2, err2 = p2.communicate(timeout=60)
    assert p1.returncode == 0, f"worker 1 failed: {out1}\n{err1}"
    assert p2.returncode == 0, f"worker 2 failed: {out2}\n{err2}"

    for wid in (1, 2):
        for i in range(15):
            r = idx.row(("feishu", "users", f"w{wid}_u{i}"))
            assert r is not None and r["last_activity_at"] == float(1000 + wid * 100 + i)
    with _segment_index(paths, write=False) as db:
        count = db.execute("SELECT COUNT(*) FROM gw_seg_files").fetchone()[0]
        assert count == 30
