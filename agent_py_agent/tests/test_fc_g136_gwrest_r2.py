"""129b-fc-gwrest-r2: 网关其余小库第 2 波评审回归测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.gateway_parts import runtime_file_retention
from agent_py_agent.agent.gateway_parts.paths import GatewayPaths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
    _ROW,
    _ensure_gw_seg_ready,
    _publish,
    _segment_index,
)
from agent_py_agent.agent.owner_activity_index import (
    OwnerActivityIndex,
    next_hint_revision,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli import prepare_runtime_db_rollback
from agent_py_agent.cli.gateway_loops import _GatewayOrphanReconciler
from agent_py_agent.cli.kept_export import export_gateway


def _make_gateway_paths(root: Path) -> GatewayPaths:
    paths = gateway_paths_from_root(root)
    for folder in (
        paths.root,
        paths.inbox,
        paths.processing,
        paths.terminal,
        paths.responses,
        paths.done,
        paths.failed,
    ):
        folder.mkdir(parents=True, exist_ok=True)
    return paths


def _create_legacy_segments_db(path: Path, *, missing_column: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path))) as conn:
        with conn:
            if missing_column:
                conn.execute("CREATE TABLE files(directory TEXT, name TEXT, PRIMARY KEY(directory, name))")
                conn.execute("INSERT INTO files VALUES('requests/terminal', 'bad.json')")
            else:
                for stmt in runtime_file_retention._LEGACY_SEG_SCHEMA:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        "requests/terminal",
                        "req_busy.json",
                        "day-2026-12-23-" + "a" * 32 + ".jsonl",
                        0,
                        120,
                        "b" * 64,
                        "requests/terminal/req_busy.json",
                        1700000000.0,
                        0,
                    ),
                )
                conn.execute("INSERT INTO policy VALUES(1, 'day', 52428800)")
                conn.execute("INSERT INTO scan VALUES(1, '{\"seed_after\":null}')")
                conn.execute("PRAGMA user_version=2")


def test_1_legacy_segment_migration_preserves_db_on_busy_and_column_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_file_retention, "_ARCHIVE_INDEX_LOCK_WAIT_SECONDS", 0.05)

    # Case A: legacy archive DB locked/busy -> migration fails, legacy DB intact, next retry succeeds.
    gw_root = tmp_path / "gw_busy"
    paths = _make_gateway_paths(gw_root)
    legacy_db = gw_root / "archive" / "terminal-segments.sqlite3"
    _create_legacy_segments_db(legacy_db)

    locker = sqlite3.connect(str(legacy_db), isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(BlockingIOError):
            with _segment_index(paths, write=False):
                pass
        assert legacy_db.exists(), "busy error must NOT delete legacy terminal-segments.sqlite3"
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    # Next attempt after lock is released succeeds and migrates the row.
    with _segment_index(paths, write=False) as db:
        assert db is not None
        row = db.execute(_ROW, ("requests/terminal", "req_busy.json")).fetchone()
        assert row is not None and row[3] == "b" * 64
    assert not legacy_db.exists()

    # Case B: schema/column mismatch -> migration fails, legacy DB intact.
    gw_bad = tmp_path / "gw_col_err"
    paths_bad = _make_gateway_paths(gw_bad)
    legacy_bad = gw_bad / "archive" / "terminal-segments.sqlite3"
    _create_legacy_segments_db(legacy_bad, missing_column=True)

    with pytest.raises(DataCorruptionError):
        with _segment_index(paths_bad, write=False):
            pass
    assert legacy_bad.exists(), "column mismatch error must NOT delete legacy terminal-segments.sqlite3"


def test_2_official_rollback_command_succeeds_with_archived_segments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    owner_home = tmp_path / "home" / "owners" / "local" / "main"
    owner_home.mkdir(parents=True)
    RuntimeRepository(owner_home / "runtime.db")

    gw_root = tmp_path / "gateway"
    paths = _make_gateway_paths(gw_root)
    payload = json.dumps({"id": "req_rb", "state": "completed"}).encode("utf-8")
    _publish(
        paths,
        [("requests/terminal", "req_rb.json", payload, time.time_ns())],
        legacy=False,
        now=1700000000.0,
        period="day",
        max_bytes=50 * 1024 * 1024,
    )
    assert not (paths.terminal / "req_rb.json").exists()

    # Preview mode
    rc_preview = prepare_runtime_db_rollback.main(
        ["--owner-home", str(owner_home), "--gateway-root", str(gw_root)]
    )
    assert rc_preview == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["state"] == "preview"
    assert preview["gateway_terminal_pack"]["state"] == "preview"
    assert preview["gateway_terminal_pack"]["indexed"] == 1

    # Apply mode
    rc_apply = prepare_runtime_db_rollback.main(
        ["--owner-home", str(owner_home), "--gateway-root", str(gw_root), "--apply"]
    )
    assert rc_apply == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["state"] == "ready"
    assert applied["gateway_terminal_pack"]["state"] == "ready"
    assert (paths.terminal / "req_rb.json").read_bytes() == payload


def test_3_export_edit_legacy_policy_and_reupgrade_reflects_change(tmp_path: Path) -> None:
    gw_root = tmp_path / "gw_reupgrade"
    paths = _make_gateway_paths(gw_root)
    with _segment_index(paths, write=True) as db, db:
        db.execute("INSERT OR REPLACE INTO gw_seg_policy VALUES(1, 'day', 52428800)")
        db.execute(
            "INSERT OR REPLACE INTO gw_seg_files VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "requests/terminal",
                "p1.json",
                "day-2026-12-23-" + "c" * 32 + ".jsonl",
                0,
                90,
                "d" * 64,
                "requests/terminal/p1.json",
                1700000100.0,
                0,
            ),
        )

    export_gateway(gw_root)
    legacy_db = gw_root / "archive" / "terminal-segments.sqlite3"
    assert legacy_db.exists()

    # Edit one policy row in the exported legacy table
    with closing(sqlite3.connect(str(legacy_db))) as conn:
        with conn:
            conn.execute("UPDATE policy SET period='week', max_bytes=12345678 WHERE id=1")

    # Simulate re-upgrade (clear in-process ready cache)
    runtime_file_retention._GW_SEG_READY_ROOTS.discard(Path(os.path.realpath(gw_root)))
    with _segment_index(paths, write=False) as db:
        assert db is not None
        policy = db.execute("SELECT period, max_bytes FROM gw_seg_policy WHERE id=1").fetchone()
        assert policy == ("week", 12345678)


def test_4_cross_process_orphan_change_visible_to_online_gateway_next_tick(tmp_path: Path) -> None:
    home_root = tmp_path / "my_agent_home"
    hpaths = home_paths(home_root)
    hpaths.owners_dir.mkdir(parents=True, exist_ok=True)
    hpaths.owner_home_dir.mkdir(parents=True, exist_ok=True)
    gw_root = runtime_paths_for_agent(None, hpaths.owner_home_dir, hpaths)["gateway_workspace"]
    gw_root.mkdir(parents=True, exist_ok=True)

    target_owner_home = home_root / "owners" / "providers" / "feishu" / "users" / "u_cross_proc"
    target_owner_home.mkdir(parents=True, exist_ok=True)

    fake_agent = SimpleNamespace(
        home_paths=hpaths,
        config=SimpleNamespace(
            owner_agent_pool_max_agents=16,
            orphan_supervision_interval_seconds=10.0,
        ),
    )
    fake_context = SimpleNamespace(
        agent=fake_agent,
        paths=SimpleNamespace(root=gw_root),
        owner_pool=None,
        owner_registry=SimpleNamespace(hard_snapshot=lambda: ()),
    )
    reconciler = _GatewayOrphanReconciler(fake_context)

    # First tick initializes startup cursor (no pending owners yet)
    reconciler._accept_changes(time.monotonic())
    assert ("feishu", "user", "u_cross_proc") not in reconciler._watched

    # Separate process writes orphan change WITHOUT calling register_gateway_root_for_home
    repo_root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": repo_root}
    child_code = (
        "import sys; "
        "from agent_py_agent.agent.owner_activity_index import note_orphan_change; "
        "note_orphan_change(sys.argv[1])"
    )
    proc = subprocess.run(
        [sys.executable, "-c", child_code, str(target_owner_home)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"child process failed: {proc.stderr}"
    assert not (home_root / "global_index" / "owner_activity.sqlite3").exists()

    # Online gateway sees the cross-process commit on the very next tick
    reconciler._accept_changes(time.monotonic())
    key = ("feishu", "user", "u_cross_proc")
    assert key in reconciler._watched
    assert reconciler._journal_seq.get(key, 0) > 0
    reconciler._journal.close()


def test_5_concurrent_gateway_writer_commits_during_segment_index_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw_root = tmp_path / "gw_rebuild_lock"
    paths = _make_gateway_paths(gw_root)
    payload = json.dumps({"id": "req_rebuild", "state": "completed"}).encode("utf-8")
    _publish(
        paths,
        [("requests/terminal", "req_rebuild.json", payload, time.time_ns())],
        legacy=False,
        now=1700000200.0,
        period="day",
        max_bytes=50 * 1024 * 1024,
    )

    # Drop gw_seg_scan & gw_seg_files so _ensure_gw_seg_ready must rebuild from archive/segments
    with kept_files.transaction(gw_root, scope="gateway", durable=True) as db:
        db.execute("DELETE FROM gw_seg_files")
        db.execute("DELETE FROM gw_seg_scan")
    runtime_file_retention._GW_SEG_READY_ROOTS.discard(Path(os.path.realpath(gw_root)))

    scan_entered = threading.Event()
    allow_scan_finish = threading.Event()
    real_archived_rows = runtime_file_retention._archived_rows

    def paused_archived_rows(p):
        scan_entered.set()
        assert allow_scan_finish.wait(timeout=5.0)
        yield from real_archived_rows(p)

    monkeypatch.setattr(runtime_file_retention, "_archived_rows", paused_archived_rows)

    rebuild_errors: list[BaseException] = []

    def run_rebuild() -> None:
        try:
            _ensure_gw_seg_ready(paths)
        except BaseException as exc:
            rebuild_errors.append(exc)

    worker = threading.Thread(target=run_rebuild)
    worker.start()
    try:
        assert scan_entered.wait(timeout=5.0), "rebuild did not enter segment scan"
        # Concurrent writer must be able to commit with wait_ms=0 while scan is in progress!
        with kept_files.transaction(gw_root, scope="gateway", durable=False, wait_ms=0) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS gw_concurrent_probe(id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT OR REPLACE INTO gw_concurrent_probe VALUES(1, 'committed_during_scan')")
    finally:
        allow_scan_finish.set()
        worker.join(timeout=5.0)

    assert not rebuild_errors
    with kept_files._borrow_read_connection(gw_root, "gateway") as conn:
        probe = conn.execute("SELECT val FROM gw_concurrent_probe WHERE id=1").fetchone()
        assert probe == ("committed_during_scan",)
        rebuilt = conn.execute(_ROW, ("requests/terminal", "req_rebuild.json")).fetchone()
        assert rebuilt is not None


def test_6_owner_activity_note_deadline_honors_zero_timeout(tmp_path: Path) -> None:
    gw_root = tmp_path / "gw_timeout"
    gw_root.mkdir()
    idx = OwnerActivityIndex(gw_root / "gateway_state.sqlite3")
    owner = ("feishu", "users", "u_timeout")
    db_path = kept_files.db_path_for_root(gw_root, "gateway")

    locker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        locker.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        with pytest.raises(BlockingIOError):
            idx.note_deadline(
                owner,
                "runtime_wake",
                1700001000.0,
                revision=next_hint_revision(),
                timeout=0.0,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 1.0, f"timeout=0 should yield immediately, took {elapsed:.2f}s"
    finally:
        locker.execute("ROLLBACK")
        locker.close()
