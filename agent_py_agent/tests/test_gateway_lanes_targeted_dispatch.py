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
    RecoveryPendingIndex,
    _INPROC_CLEAN_STATE,
    _INPROC_PENDING_DEBT,
    _INPROC_SCAN_CURSORS_LOCK,
    _resolved_db_key,
    record_canonical_change,
    register_recovery_target_waker,
)
from agent_py_agent.agent.gateway_parts.request_worker import GatewayInboxScanGate
from agent_py_agent.cli.gateway_loops import (
    LaneIdle,
    LoopErrorBackoff,
    _RequestDispatcher,
)


def _write_receipt(paths, request_id: str, *, state: str = "consumed") -> Path:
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
            _write_receipt(self.paths, "gwreq-001", state="consumed")
            self.assertEqual(received, ["gwreq-001"])

            index = RecoveryPendingIndex(self.root)
            has_debt, debt_ids = index.inproc_pending_state("receipt")
            self.assertIs(has_debt, True)
            self.assertIn("gwreq-001", debt_ids)

            delivery.reconcile_gateway_input_receipts(
                self.paths,
                SimpleNamespace(config=SimpleNamespace()),
                limit=64,
                target_ids=("gwreq-001",),
            )
            has_debt_after, debt_after = index.inproc_pending_state("receipt")
            self.assertNotEqual(has_debt_after, True)
            self.assertEqual(debt_after, ())
        finally:
            unregister()

    def test_targeted_receipt_reconcile_only_touches_target_and_skips_cursor(self) -> None:
        _write_receipt(self.paths, "gwreq-a", state="consumed")
        _write_receipt(self.paths, "gwreq-b", state="consumed")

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
        with index.connect():
            pass
        info = index.path.stat()
        index._note_inproc_clean("terminal", (info.st_dev, info.st_ino))
        self.assertEqual(index.inproc_pending_state("terminal", check_identity=True), (False, ()))

        db_path = index.path
        replacement = db_path.with_suffix(".sqlite3.replacement")
        replacement.write_bytes(db_path.read_bytes())
        os.replace(replacement, db_path)

        self.assertEqual(index.inproc_pending_state("terminal", check_identity=True), (None, ()))

        while ready_index.reconcile_ready_slice(self.paths.inbox):
            pass
        ready_db = ready_index._database(self.paths.inbox)
        self.assertIn(str(self.paths.inbox), ready_index._INPROC_READY_SETTLED_AUDIT)
        ready_rep = ready_db.with_suffix(".sqlite3.replacement")
        ready_rep.write_bytes(ready_db.read_bytes())
        os.replace(ready_rep, ready_db)

        with patch.object(ready_index, "_reconcile_ready_page", return_value=False) as mocked_page:
            ready_index.reconcile_ready_slice(self.paths.inbox)
        self.assertEqual(mocked_page.call_count, 1)

    def test_crash_restart_recovery_catches_up_after_inproc_state_cleared(self) -> None:
        _write_receipt(self.paths, "gwreq-crash", state="consumed")

        index = RecoveryPendingIndex(self.root)
        key = (_resolved_db_key(index.path), "receipt")
        with _INPROC_SCAN_CURSORS_LOCK:
            _INPROC_PENDING_DEBT.pop(key, None)
            _INPROC_CLEAN_STATE.pop(key, None)

        self.assertEqual(index.inproc_pending_state("receipt"), (None, ()))
        summary = delivery.reconcile_gateway_input_receipts(
            self.paths,
            SimpleNamespace(config=SimpleNamespace()),
            limit=64,
        )
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["errors"], 0)
        rows = dict((rid, pending) for rid, _ver, pending in index.versions("receipt", ("gwreq-crash",)))
        self.assertEqual(rows.get("gwreq-crash"), 0)

    def test_corrupt_receipt_does_not_block_other_targeted_receipt(self) -> None:
        bad_path = self.root / "input_receipts" / "gwreq-bad.json"
        bad_path.write_text("{corrupt-json", encoding="utf-8")
        record_canonical_change(bad_path)
        _write_receipt(self.paths, "gwreq-good", state="consumed")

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
        record_canonical_change(link_path)

        summary = delivery.reconcile_gateway_input_receipts(
            self.paths,
            SimpleNamespace(config=SimpleNamespace()),
            limit=64,
            target_ids=("gwreq-sym",),
        )
        self.assertEqual(summary["queued"], 0)
        self.assertGreaterEqual(summary["errors"] + summary["quarantined"], 1)

    def test_ensure_gateway_folders_not_rechecked_after_startup(self) -> None:
        gate = GatewayInboxScanGate()
        self.assertIsNone(gate._folders_checked_at)
        gate.note_folders_ensured()
        self.assertIsNotNone(gate._folders_checked_at)
        self.assertFalse(gate.folders_recheck_due())


if __name__ == "__main__":
    unittest.main()
