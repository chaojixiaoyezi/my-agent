"""Tests for dispatch-cut 03: terminal_projection idle cache and empty work_state coalescing."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import recovery, recovery_pending_index
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import readonly_sqlite, verified_read_cache
from agent_py_agent.agent.runtime_db.recovery_guard import request_runtime_db_recovery
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield


def _write_settled_terminal(paths, req_id: str, *, owner_id: str) -> tuple[Path, str]:
    t_path = paths.terminal / f"{req_id}.json"
    t_path.write_text(
        json.dumps(
            {
                "schema_version": "gateway_terminal_request.v1",
                "id": req_id,
                "owner_id": owner_id,
                "status": "done",
                "created_at": time.time() - 60.0,
                "finished_at": time.time() - 50.0,
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    done_path = paths.done / f"{req_id}.json"
    done_path.write_text("{}", encoding="utf-8")
    resp_path = paths.responses / f"{req_id}.json"
    resp_path.write_text("{}", encoding="utf-8")
    marker_path = recovery._terminal_projection_marker_path(paths, req_id)
    marker_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker_path.write_text(
        json.dumps(
            {
                "schema_version": recovery._TERMINAL_PROJECTION_MARKER_SCHEMA,
                "display_derivation_version": 1,
                "settlement_pending": False,
                "capability_closeout_pending": False,
                "request_id": req_id,
                "projection_folder": paths.done.name,
                "canonical_stamp": recovery._terminal_projection_file_stamp(t_path),
                "projection_stamp": recovery._terminal_projection_file_stamp(done_path),
                "response_stamp": recovery._terminal_projection_file_stamp(resp_path),
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return t_path, recovery_pending_index.projection_file_stamp(t_path)


def _make_settled_terminal_env(tmp_path: Path):
    gw_root = tmp_path / "gateway"
    gw_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = gateway_paths_from_root(gw_root)
    for folder in (
        paths.inbox, paths.processing, paths.terminal, paths.done, paths.failed,
        paths.responses, paths.root / "projection_state", paths.root / "projection_state" / "terminal_markers",
    ):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Both local/main TUI and Feishu user owner terminal records.
    _, s1 = _write_settled_terminal(paths, "term-tui-001", owner_id="local/main")
    _, s2 = _write_settled_terminal(paths, "term-feishu-001", owner_id="feishu-user-syn-01")

    idx = recovery_pending_index.RecoveryPendingIndex(paths.root)
    t_info = paths.terminal.lstat()
    t_id = f"{t_info.st_dev}:{t_info.st_ino}"
    t_stamp = f"{t_id}:{t_info.st_mtime_ns}:{t_info.st_ctime_ns}"
    with idx.connect() as db:
        db.executemany(
            "INSERT OR REPLACE INTO entries(kind, request_id, version, pending, stamp) VALUES (?,?,?,?,?)",
            [("terminal", "term-tui-001", 1, 0, s1), ("terminal", "term-feishu-001", 2, 0, s2)],
        )
        db.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
            [
                ("sequence", "10"),
                ("progress_terminal", "1"),
                ("quarantined_terminal", "0"),
                ("identity_terminal", t_id),
                ("directory_terminal", t_stamp),
                ("pass_terminal", t_stamp),
                ("cookie_terminal", ""),
                ("scan_after_terminal", str(time.time() + 3600.0)),
            ],
        )
    (paths.root / "projection_state" / "terminal_cursor.json").write_text(
        json.dumps(
            {
                "schema_version": "gateway_terminal_projection_cursor.v1",
                "last_name": "",
                "directory_stamp": list(recovery._terminal_directory_stamp(paths.terminal)),
                "caught_up": True,
                "settlement_pending": False,
                "quarantined": 0,
                "full_scan_at": time.time(),
                "updated_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    with recovery._TERMINAL_MARKER_AUDIT_LOCK:
        recovery._TERMINAL_AUDIT_AFTER[paths.terminal] = time.time() + 3600.0
    agent = SimpleNamespace(config=AgentConfig())
    return paths, agent


def _spy_ro_opens(monkeypatch):
    count = [0]
    real = recovery_pending_index.readonly_sqlite_connection

    @contextmanager
    def wrapped(*args, **kwargs):
        count[0] += 1
        with real(*args, **kwargs) as db:
            yield db

    monkeypatch.setattr(recovery_pending_index, "readonly_sqlite_connection", wrapped)
    return count


def test_terminal_projection_equivalence_writes_renames_deletions_and_recovery_intent(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths, agent = _make_settled_terminal_env(tmp_path)

    # Steady pass returns (0, []).
    page1: dict = {}
    assert recovery.repair_gateway_terminal_projections(
        paths, agent=agent, limit=16, full_scan=False, page_report=page1, deadline=time.monotonic() + 5.0,
    ) == (0, [])

    # (1) Product terminal write (pre-write registration) -> no idle claim; the registered row is on the next page.
    new_term = paths.terminal / "term-feishu-002.json"
    write_json_file_atomic(new_term, {"id": "term-feishu-002", "owner_id": "feishu-user-syn-02"})
    idx = recovery_pending_index.RecoveryPendingIndex(paths.root, blocking=False, deadline=time.monotonic() + 5.0)
    page, idle = idx.maintenance_page("terminal", paths.terminal, after="", limit=16, audit_due=False)
    assert idle is None and [key for key, _version in page] == ["term-feishu-002"]

    # (2) Unregistered rename in the same directory (no product writer moves files into terminal/): R5-D no longer
    #     rescans the whole directory on every directory change; the hourly full discovery pass finds the new name.
    renamed = paths.terminal / "term-tui-002.json"
    os.replace(new_term, renamed)
    with recovery_pending_index.RecoveryPendingIndex(paths.root).connect() as db:
        db.execute("UPDATE meta SET value=? WHERE key='scan_after_terminal'", (str(time.time() - 1.0),))
    recovery_pending_index.RecoveryPendingIndex(paths.root).refresh("terminal", paths.terminal)
    with recovery_pending_index.RecoveryPendingIndex(paths.root)._read_connection() as db:
        row = db.execute("SELECT pending FROM entries WHERE kind='terminal' AND request_id='term-tui-002'").fetchone()
    assert row == (1,)

    # (3) Delete the renamed file; the projector forgets both missing rows -> returns idle=0 again.
    renamed.unlink()
    recovery.repair_gateway_terminal_projections(
        paths, agent=agent, limit=16, full_scan=False, page_report={}, deadline=time.monotonic() + 5.0,
    )
    idx = recovery_pending_index.RecoveryPendingIndex(paths.root, blocking=False, deadline=time.monotonic() + 5.0)
    page, idle = idx.maintenance_page("terminal", paths.terminal, after="", limit=16, audit_due=False)
    assert (page, idle) == ((), 0)

    # (4) Pending recovery intent on recovery_pending.sqlite3 invalidates cached idle state.
    request_runtime_db_recovery(idx.path, reason="synthetic_test_intent")
    with pytest.raises((BlockingIOError, readonly_sqlite.ProjectionReadUnavailableError)):
        idx.maintenance_page("terminal", paths.terminal, after="", limit=16, audit_due=False)


def test_terminal_projection_no_stale_answer_after_pending_begin(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths, _agent = _make_settled_terminal_env(tmp_path)
    idx = recovery_pending_index.RecoveryPendingIndex(paths.root, blocking=False, deadline=time.monotonic() + 5.0)

    # Warm steady idle cache.
    assert idx.maintenance_page("terminal", paths.terminal, after="", limit=16, audit_due=False) == ((), 0)

    # Record a new pending change directly in recovery_pending.sqlite3 without touching terminal dir.
    ver = recovery_pending_index.RecoveryPendingIndex(paths.root).begin("terminal", "term-feishu-001")
    page, idle = idx.maintenance_page("terminal", paths.terminal, after="", limit=16, audit_due=False)
    assert idle is None
    assert page == (("term-feishu-001", ver),)


def test_terminal_projection_regression_guard_steady_zero_opens_and_empty_audit_coalescing(tmp_path, monkeypatch):
    from agent_py_agent.agent.io.sqlite_scope import sqlite_lane_read_scope

    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths, agent = _make_settled_terminal_env(tmp_path)

    with sqlite_lane_read_scope():
        # Linux 上 SQLite 首次打开 WAL 可能改变 ctime，按常驻车道寿命预热物理连接并写入缓存。
        assert recovery.repair_gateway_terminal_projections(
            paths, agent=agent, limit=16, full_scan=False, page_report={}, deadline=time.monotonic() + 5.0,
        ) == (0, [])
        assert recovery.repair_gateway_terminal_projections(
            paths, agent=agent, limit=16, full_scan=False, page_report={}, deadline=time.monotonic() + 5.0,
        ) == (0, [])

        # Steady-state cut: 0 readonly SQLite opens when terminal dir & DB are unchanged and audit not due.
        opens = _spy_ro_opens(monkeypatch)
        assert recovery.repair_gateway_terminal_projections(
            paths, agent=agent, limit=16, full_scan=False, page_report={}, deadline=time.monotonic() + 5.0,
        ) == (0, [])
        assert opens[0] == 0, f"expected 0 readonly SQLite opens on steady terminal pass, got {opens[0]}"

        # Hot-path cut: audit_due=True with 0 pending items coalesces page() + terminal_work_state().
        # Baseline does 5 opens (maintenance_page + refresh_snapshot + refresh_recheck + page + terminal_work_state);
        # with cut, page + terminal_work_state share 1 open -> <= 4 opens.
        with recovery._TERMINAL_MARKER_AUDIT_LOCK:
            recovery._TERMINAL_AUDIT_AFTER[paths.terminal] = 0.0
        opens[0] = 0
        assert recovery.repair_gateway_terminal_projections(
            paths, agent=agent, limit=16, full_scan=False, page_report={}, deadline=time.monotonic() + 5.0,
        ) == (0, [])
        assert opens[0] <= 4, f"expected <=4 readonly SQLite opens on empty audit-due pass, got {opens[0]}"


def test_pending_terminal_page_finishes_read_scope(tmp_path, monkeypatch):
    directory = tmp_path / "terminal"
    directory.mkdir(mode=0o700)
    index = recovery_pending_index.RecoveryPendingIndex(tmp_path)
    version = index.begin("terminal", "pending")
    read_connection = index._read_connection
    completed = []

    @contextmanager
    def track_scope():
        with read_connection() as db:
            yield db
        completed.append(True)

    monkeypatch.setattr(index, "_read_connection", track_scope)
    page, idle = index.maintenance_page("terminal", directory, after="", limit=16)
    assert page == (("pending", version),) and idle is None
    assert completed == [True]
