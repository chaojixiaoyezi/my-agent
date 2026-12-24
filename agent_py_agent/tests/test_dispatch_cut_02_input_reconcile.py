"""Tests for dispatch-cut 02: input_reconcile idle caches and hot-path read coalescing."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import (
    inbox_fairness,
    input_delivery_service,
    recovery_pending_index,
)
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


def _write_receipt(receipt_dir: Path, req_id: str, *, owner_id: str) -> Path:
    path = receipt_dir / f"{req_id}.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "gateway_input_receipt.v1",
                "id": req_id,
                "owner_id": owner_id,
                "state": "consumed",
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return path


def _make_settled_receipt_env(tmp_path: Path):
    gw_root = tmp_path / "gateway"
    gw_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = gateway_paths_from_root(gw_root)
    receipt_dir = paths.root / "input_receipts"
    for folder in (paths.inbox, paths.processing, paths.terminal, receipt_dir, receipt_dir / "state"):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Both local/main TUI and Feishu user owner receipts.
    p1 = _write_receipt(receipt_dir, "rcpt-tui-001", owner_id="local/main")
    p2 = _write_receipt(receipt_dir, "rcpt-feishu-001", owner_id="feishu-user-syn-01")
    s1 = recovery_pending_index.projection_file_stamp(p1)
    s2 = recovery_pending_index.projection_file_stamp(p2)

    idx = recovery_pending_index.RecoveryPendingIndex(paths.root)
    r_info = receipt_dir.lstat()
    r_id = f"{r_info.st_dev}:{r_info.st_ino}"
    r_stamp = f"{r_id}:{r_info.st_mtime_ns}:{r_info.st_ctime_ns}"
    with idx.connect() as db:
        db.executemany(
            "INSERT OR REPLACE INTO entries(kind, request_id, version, pending, stamp) VALUES (?,?,?,?,?)",
            [("receipt", "rcpt-tui-001", 1, 0, s1), ("receipt", "rcpt-feishu-001", 2, 0, s2)],
        )
        db.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
            [
                ("sequence", "10"),
                ("progress_receipt", "1"),
                ("quarantined_receipt", "0"),
                ("identity_receipt", r_id),
                ("directory_receipt", r_stamp),
                ("pass_receipt", r_stamp),
                ("cookie_receipt", ""),
                ("scan_after_receipt", str(time.time() + 3600.0)),
            ],
        )
    (receipt_dir / "state" / "reconcile_cursor.json").write_text(
        json.dumps({"schema_version": "gateway_input_reconcile_cursor.v1", "last_name": "", "updated_at": time.time()}),
        encoding="utf-8",
    )
    # Create inbox_fairness ledger DB with 0 active reservations.
    with inbox_fairness._connect(paths, create=True) as conn:
        assert conn is not None
    agent = SimpleNamespace(config=AgentConfig())
    return paths, agent, receipt_dir


def test_input_reconcile_equivalence_writes_renames_deletions_and_recovery_intent(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths, agent, receipt_dir = _make_settled_receipt_env(tmp_path)

    # Steady pass returns settled summary.
    s1 = input_delivery_service.reconcile_gateway_input_receipts(
        paths, agent, limit=16, deadline=time.monotonic() + 5.0,
    )
    assert s1["receipt_domain_settled"] is True
    assert s1["quarantined"] == 0

    # Second steady pass matches identically.
    s2 = input_delivery_service.reconcile_gateway_input_receipts(
        paths, agent, limit=16, deadline=time.monotonic() + 5.0,
    )
    assert s2 == s1

    # (1) Product receipt write (pre-write registration) -> cache bypassed & receipt reconciled on the next pass.
    new_rcpt = input_delivery_service.gateway_input_receipt_path(paths, "rcpt-feishu-002")
    write_json_file_atomic(new_rcpt, {"schema_version": "gateway_input_receipt.v1", "id": "rcpt-feishu-002",
                                      "owner_id": "feishu-user-syn-02", "state": "consumed"})
    s3 = input_delivery_service.reconcile_gateway_input_receipts(
        paths, agent, limit=16, deadline=time.monotonic() + 5.0,
    )
    assert s3.get("receipt_domain_settled") is not True
    with recovery_pending_index.RecoveryPendingIndex(paths.root)._read_connection() as db:
        row = db.execute("SELECT request_id FROM entries WHERE kind='receipt' AND request_id='rcpt-feishu-002'").fetchone()
    assert row == ("rcpt-feishu-002",)

    # (2) Unregistered rename in the same directory: R5-D no longer rescans the whole directory on every directory
    #     change; the hourly full discovery pass is the safety net and finds the new name once it is due.
    renamed = receipt_dir / "rcpt-tui-002.json"
    os.replace(new_rcpt, renamed)
    with recovery_pending_index.RecoveryPendingIndex(paths.root).connect() as db:
        db.execute("UPDATE meta SET value=? WHERE key='scan_after_receipt'", (str(time.time() - 1.0),))
    s4 = input_delivery_service.reconcile_gateway_input_receipts(
        paths, agent, limit=16, deadline=time.monotonic() + 5.0,
    )
    assert s4.get("receipt_domain_settled") is not True
    with recovery_pending_index.RecoveryPendingIndex(paths.root)._read_connection() as db:
        row = db.execute("SELECT request_id FROM entries WHERE kind='receipt' AND request_id='rcpt-tui-002'").fetchone()
    assert row == ("rcpt-tui-002",)

    # (3) Delete receipt -> directory changes -> no stale settled claim.
    renamed.unlink()
    s5 = input_delivery_service.reconcile_gateway_input_receipts(
        paths, agent, limit=16, deadline=time.monotonic() + 5.0,
    )
    assert s5["errors"] == 0

    # (4) Pending recovery intent on recovery_pending.sqlite3 invalidates cached idle state.
    db_path = recovery_pending_index.RecoveryPendingIndex(paths.root).path
    r_info = receipt_dir.lstat()
    r_id = f"{r_info.st_dev}:{r_info.st_ino}"
    r_stamp = f"{r_id}:{r_info.st_mtime_ns}:{r_info.st_ctime_ns}"
    with recovery_pending_index.RecoveryPendingIndex(paths.root).connect() as db:
        db.execute("UPDATE meta SET value=? WHERE key='directory_receipt'", (r_stamp,))
        db.execute("UPDATE meta SET value=? WHERE key='pass_receipt'", (r_stamp,))
        db.execute("UPDATE meta SET value='' WHERE key='cookie_receipt'")
        db.execute("UPDATE entries SET pending=0 WHERE kind='receipt'")
    assert input_delivery_service.reconcile_gateway_input_receipts(
        paths, agent, limit=16, deadline=time.monotonic() + 5.0,
    )["receipt_domain_settled"] is True

    request_runtime_db_recovery(db_path, reason="synthetic_test_intent")
    idx = recovery_pending_index.RecoveryPendingIndex(paths.root, blocking=False, deadline=time.monotonic() + 5.0)
    with pytest.raises((BlockingIOError, readonly_sqlite.ProjectionReadUnavailableError)):
        idx.maintenance_page("receipt", receipt_dir, after="", limit=16)


def test_inbox_fairness_no_stale_answer_after_reservation_insert(tmp_path, monkeypatch):
    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths, _agent, _receipt_dir = _make_settled_receipt_env(tmp_path)

    # Warm idle cache (empty inbox_reservations).
    assert inbox_fairness.reconcile_gateway_inbox(paths, limit=16, slice_ms=75) is None

    # Insert a future reservation directly into ledger DB -> must invalidate cache and return finite wait.
    future_probe = time.time() + 120.0
    with inbox_fairness._connect(paths, create=True) as conn:
        conn.execute(
            "INSERT INTO inbox_reservations(request_id, ticket, owner, size, source, pid, process_start, probe_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("req-syn-1", "t1", "feishu-user-syn-01", 64, "http", os.getpid(), "", future_probe),
        )
    wait = inbox_fairness.reconcile_gateway_inbox(paths, limit=16, slice_ms=75)
    assert wait is not None and 0.0 < wait <= 125.0


def test_input_reconcile_regression_guard_steady_zero_opens_and_hot_coalescing(tmp_path, monkeypatch):
    from agent_py_agent.agent.io.sqlite_scope import sqlite_lane_read_scope

    verified_read_cache.clear_verified_read_cache()
    monkeypatch.setattr(verified_read_cache, "cache_entry_trustworthy", lambda _ns: True)
    paths, agent, receipt_dir = _make_settled_receipt_env(tmp_path)

    with sqlite_lane_read_scope():
        # Linux 上 SQLite 首次打开 WAL 可能改变 ctime，按常驻车道寿命预热物理连接并写入缓存。
        assert inbox_fairness.reconcile_gateway_inbox(paths, limit=16, slice_ms=75) is None
        assert inbox_fairness.reconcile_gateway_inbox(paths, limit=16, slice_ms=75) is None
        s1 = input_delivery_service.reconcile_gateway_input_receipts(
            paths, agent, limit=16, deadline=time.monotonic() + 5.0,
        )
        assert s1["receipt_domain_settled"] is True
        s1b = input_delivery_service.reconcile_gateway_input_receipts(
            paths, agent, limit=16, deadline=time.monotonic() + 5.0,
        )
        assert s1b["receipt_domain_settled"] is True

        # Spy on inbox_fairness._connect and recovery_pending_index.readonly_sqlite_connection.
        inbox_opens = [0]
        real_inbox_connect = inbox_fairness._connect

        @contextmanager
        def spy_inbox(*args, **kwargs):
            inbox_opens[0] += 1
            with real_inbox_connect(*args, **kwargs) as conn:
                yield conn

        ro_opens = [0]
        real_ro = recovery_pending_index.readonly_sqlite_connection

        @contextmanager
        def spy_ro(*args, **kwargs):
            ro_opens[0] += 1
            with real_ro(*args, **kwargs) as db:
                yield db

        monkeypatch.setattr(inbox_fairness, "_connect", spy_inbox)
        monkeypatch.setattr(recovery_pending_index, "readonly_sqlite_connection", spy_ro)

        # Steady-state cut: 0 opens on inbox_fairness AND 0 opens on recovery_pending.sqlite3.
        assert inbox_fairness.reconcile_gateway_inbox(paths, limit=16, slice_ms=75) is None
        assert inbox_opens[0] == 0, f"expected 0 inbox_fairness opens on steady hit, got {inbox_opens[0]}"
        s2 = input_delivery_service.reconcile_gateway_input_receipts(
            paths, agent, limit=16, deadline=time.monotonic() + 5.0,
        )
        assert s2["receipt_domain_settled"] is True
        assert ro_opens[0] == 0, f"expected 0 recovery_pending opens on steady hit, got {ro_opens[0]}"

        # Hot-path cut: trigger a non-idle audit scan with existing unchanged receipts (no writes needed).
        # Baseline does 4+ readonly opens (refresh_snapshot + refresh_recheck + page + quarantined_count);
        # with cut, recheck+page+quarantined coalesce into <= 2 opens (no separate page or quarantine open).
        with recovery_pending_index.RecoveryPendingIndex(paths.root).connect() as db:
            db.execute("UPDATE meta SET value='stale-dir-stamp' WHERE key='directory_receipt'")
        ro_opens[0] = 0
        input_delivery_service.reconcile_gateway_input_receipts(
            paths, agent, limit=16, deadline=time.monotonic() + 5.0,
        )
        assert ro_opens[0] <= 2, f"expected <=2 readonly SQLite opens on hot read-only pass, got {ro_opens[0]}"


def test_due_reservation_finishes_read_scope_before_reconciliation(tmp_path, monkeypatch):
    root = tmp_path / "gateway"
    paths = gateway_paths_from_root(root)
    paths.inbox.mkdir(parents=True, mode=0o700)
    (paths.inbox / "pending.json").write_text('{"id":"pending"}', encoding="utf-8")
    connect = inbox_fairness._connect
    with connect(paths, create=True) as db:
        db.execute("INSERT INTO inbox_reservations VALUES (?,?,?,?,?,?,?,?)",
                   ("pending", "ticket", "local/main", 1, "http", 0, None, time.time() - 1))

    completed = []

    @contextmanager
    def track_scope(*args, **kwargs):
        with connect(*args, **kwargs) as db:
            yield db
        completed.append("read" if kwargs.get("respect_request_deadline", True) else "write")

    monkeypatch.setattr(inbox_fairness, "_connect", track_scope)
    assert inbox_fairness._reap_page(paths, 16, hints=(), slice_ms=75) == (False, 0.0)
    assert completed == ["read", "write"]
