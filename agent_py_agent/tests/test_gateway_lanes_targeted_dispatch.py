"""Unit tests for 101-fc-gateway-lanes targeted dispatch, coalescing, zero-call idle, and safety invariants."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import request_ready_index as ready_index
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    _INPROC_CLEAN_STATE,
    _INPROC_PENDING_DEBT,
    _INPROC_SCAN_CURSORS_LOCK,
    RecoveryPendingIndex,
    _resolved_db_key,
    register_recovery_target_waker,
)
from agent_py_agent.agent.gateway_parts.request_worker import GatewayInboxScanGate
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.gateway_loops import (
    LaneIdle,
    LoopErrorBackoff,
    _RequestDispatcher,
)
from agent_py_agent.tests.kept_helpers import put_kept


def _write_receipt(paths, request_id: str, *, state: str = "consumed", pending: bool = False) -> Path:
    prepared = {
        "id": request_id,
        "kind": "ask",
        "goal": "test input",
        "metadata": {"client_input_digest": f"test-digest-{request_id}"},
    }
    receipt = delivery.GatewayInputReceipt(
        request_id=request_id,
        client_input_digest=delivery._prepared_request_digest(prepared),
        client_message_id=request_id,
        state=state,
        prepared_request=prepared,
        prepared_payload_digest=delivery._prepared_payload_digest(prepared),
        guidance_dedupe_key=request_id,
    )
    path = delivery.gateway_input_receipt_path(paths, request_id)
    write_json_file_atomic(path, receipt.to_dict())
    if pending:
        kept_files.set_pending_cas(path, 1)
    return path


class TestGatewayLanesTargetedDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "gateway"
        self.paths = gateway_paths_from_root(self.root)
        ensure_gateway_folders(self.paths)
        (self.root / "input_receipts").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_target_waker_delivers_exact_request_id_and_tracks_inproc_debt(self) -> None:
        received: list[str] = []
        unregister = register_recovery_target_waker(self.root, "receipt", received.append)
        try:
            # Normal closeout writes everything in one transaction: no pending debt and no wake.
            _write_receipt(self.paths, "gwreq-001", state="consumed")
            self.assertEqual(received, [])

            index = RecoveryPendingIndex(self.root)
            self.assertEqual(index.inproc_pending_state("receipt"), (False, ()))
            clean_rows = {rid: pending for rid, _ver, pending in index.versions("receipt", ("gwreq-001",))}
            self.assertEqual(clean_rows.get("gwreq-001"), 0)

            # Intentionally plant an unsettled debt via put_kept and verify it is tracked and repaired once.
            debt_prepared = {
                "id": "gwreq-002",
                "kind": "ask",
                "goal": "test input",
                "metadata": {"client_input_digest": "test-digest-gwreq-002"},
            }
            debt_receipt = delivery.GatewayInputReceipt(
                request_id="gwreq-002",
                client_input_digest=delivery._prepared_request_digest(debt_prepared),
                client_message_id="gwreq-002",
                state="consumed",
                prepared_request=debt_prepared,
                prepared_payload_digest=delivery._prepared_payload_digest(debt_prepared),
                guidance_dedupe_key="gwreq-002",
            )
            debt_path = delivery.gateway_input_receipt_path(self.paths, "gwreq-002")
            put_kept(debt_path, debt_receipt.to_dict())
            kept_files.set_pending_cas(debt_path, 1)
            self.assertEqual(received, [])

            has_debt, debt_ids = index.inproc_pending_state("receipt")
            self.assertIs(has_debt, True)
            self.assertEqual(debt_ids, ("gwreq-002",))

            summary = delivery.reconcile_gateway_input_receipts(
                self.paths,
                SimpleNamespace(config=SimpleNamespace()),
                limit=64,
                target_ids=("gwreq-002",),
            )
            self.assertEqual(summary["checked"], 1)
            self.assertEqual(summary["errors"], 0)
            has_debt_after, debt_after = index.inproc_pending_state("receipt")
            self.assertNotEqual(has_debt_after, True)
            self.assertEqual(debt_after, ())
            rows_after = {rid: pending for rid, _ver, pending in index.versions("receipt", ("gwreq-002",))}
            self.assertEqual(rows_after.get("gwreq-002"), 0)

            second = delivery.reconcile_gateway_input_receipts(
                self.paths,
                SimpleNamespace(config=SimpleNamespace()),
                limit=64,
                target_ids=("gwreq-002",),
            )
            self.assertEqual(second["checked"], 0)
        finally:
            unregister()

    def test_targeted_receipt_reconcile_only_touches_target_and_skips_cursor(self) -> None:
        _write_receipt(self.paths, "gwreq-a", state="consumed", pending=True)
        _write_receipt(self.paths, "gwreq-b", state="consumed", pending=True)

        summary = delivery.reconcile_gateway_input_receipts(
            self.paths,
            SimpleNamespace(config=SimpleNamespace()),
            limit=64,
            target_ids=("gwreq-a",),
        )
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["errors"], 0)
        self.assertFalse((self.root / "projection_state" / "reconcile_cursor.json").exists())

        index = RecoveryPendingIndex(self.root)
        has_debt, debt_ids = index.inproc_pending_state("receipt")
        self.assertIs(has_debt, True)
        self.assertEqual(debt_ids, ("gwreq-b",))

    def test_zero_file_calls_when_clean_and_no_debt(self) -> None:
        index = RecoveryPendingIndex(self.root)
        with index.connect():
            pass
        info = index.path.stat()
        index._note_inproc_clean("terminal", (info.st_dev, info.st_ino))
        index._note_inproc_clean("receipt", (info.st_dev, info.st_ino))
        self.assertEqual(index.inproc_pending_state("terminal"), (False, ()))
        self.assertEqual(index.inproc_pending_state("receipt"), (False, ()))

        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
        dispatcher._terminal_projection_startup = False
        dispatcher._projection_backoff = LoopErrorBackoff()
        dispatcher._reconcile_backoff = LoopErrorBackoff()
        dispatcher._inbox_recheck_wait = None

        with patch.object(sqlite3, "connect", side_effect=AssertionError("must not open sqlite when clean")):
            proj_wait = dispatcher._projection_lane_step(woken=True)
            rec_wait = dispatcher._reconcile_lane_step(woken=True)
        self.assertIsInstance(proj_wait, LaneIdle)
        self.assertIsInstance(rec_wait, LaneIdle)

        settled_events: list[float] = []
        while ready_index.reconcile_ready_slice(self.paths.inbox, on_settled=settled_events.append):
            pass
        self.assertTrue(settled_events)
        with patch.object(sqlite3, "connect", side_effect=AssertionError("must not open ready sqlite when settled")):
            self.assertFalse(ready_index.reconcile_ready_slice(self.paths.inbox))

    def test_db_replacement_invalidates_clean_cache_on_next_check(self) -> None:
        index = RecoveryPendingIndex(self.root)
        self.assertEqual(index.inproc_pending_state("receipt", check_identity=True), (False, ()))

        other_root = Path(self._tmp.name) / "other_gateway"
        other_paths = gateway_paths_from_root(other_root)
        ensure_gateway_folders(other_paths)
        _write_receipt(other_paths, "gwreq-replaced", state="consumed", pending=True)
        write_json_file_atomic(
            other_paths.inbox / "gwreq-replaced-inbox.json",
            {"id": "gwreq-replaced-inbox", "status": "pending", "kind": "ask", "goal": "replaced"},
        )
        kept_files.close_connections(other_root, scope="gateway")
        kept_files.close_connections(self.root, scope="gateway")

        db_path = self.root / "gateway_state.sqlite3"
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        replacement = db_path.with_suffix(".sqlite3.replacement")
        replacement.write_bytes((other_root / "gateway_state.sqlite3").read_bytes())
        os.replace(replacement, db_path)
        kept_files._GATEWAY_DB_SEEN_AT.clear()

        self.assertEqual(index.inproc_pending_state("receipt", check_identity=True), (True, ("gwreq-replaced",)))

        page = ready_index.select_ready_requests(self.paths.inbox)
        self.assertEqual([path.name for path, _payload in page.candidates], ["gwreq-replaced-inbox.json"])

    def test_crash_restart_recovery_catches_up_after_inproc_state_cleared(self) -> None:
        _write_receipt(self.paths, "gwreq-crash", state="consumed", pending=True)

        index = RecoveryPendingIndex(self.root)
        key = (_resolved_db_key(index.path), "receipt")
        with _INPROC_SCAN_CURSORS_LOCK:
            _INPROC_PENDING_DEBT.pop(key, None)
            _INPROC_CLEAN_STATE.pop(key, None)
        kept_files.close_connections(self.root, scope="gateway")

        self.assertEqual(index.inproc_pending_state("receipt"), (True, ("gwreq-crash",)))
        summary = delivery.reconcile_gateway_input_receipts(
            self.paths,
            SimpleNamespace(config=SimpleNamespace()),
            limit=64,
        )
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["errors"], 0)
        rows = {rid: pending for rid, _ver, pending in index.versions("receipt", ("gwreq-crash",))}
        self.assertEqual(rows.get("gwreq-crash"), 0)

    def test_corrupt_receipt_does_not_block_other_targeted_receipt(self) -> None:
        bad_path = self.root / "input_receipts" / "gwreq-bad.json"
        kept_files.write(bad_path, b"{corrupt-json")
        _write_receipt(self.paths, "gwreq-good", state="consumed", pending=True)

        summary = delivery.reconcile_gateway_input_receipts(
            self.paths,
            SimpleNamespace(config=SimpleNamespace()),
            limit=64,
            target_ids=("gwreq-bad", "gwreq-good"),
        )
        self.assertEqual(summary["checked"], 1)
        self.assertGreaterEqual(summary["quarantined"] + summary["errors"], 1)
        index = RecoveryPendingIndex(self.root)
        has_debt, debt_ids = index.inproc_pending_state("receipt")
        self.assertNotIn("gwreq-good", debt_ids)

    def test_symlink_receipt_is_rejected_and_does_not_escape(self) -> None:
        outside = Path(self._tmp.name) / "outside.json"
        outside.write_text(json.dumps({"request_id": "gwreq-sym"}), encoding="utf-8")
        link_path = self.root / "input_receipts" / "gwreq-sym.json"
        os.symlink(outside, link_path)
        kept_files.close_connections(self.root, scope="gateway")

        summary = delivery.reconcile_gateway_input_receipts(
            self.paths,
            SimpleNamespace(config=SimpleNamespace()),
            limit=64,
            target_ids=("gwreq-sym",),
        )
        self.assertEqual(summary["queued"], 0)
        self.assertFalse(kept_files.exists(link_path))

    def test_ensure_gateway_folders_not_rechecked_after_startup(self) -> None:
        gate = GatewayInboxScanGate()
        self.assertIsNone(gate._folders_checked_at)
        gate.note_folders_ensured()
        self.assertIsNotNone(gate._folders_checked_at)
        self.assertFalse(gate.folders_recheck_due())


if __name__ == "__main__":
    unittest.main()
