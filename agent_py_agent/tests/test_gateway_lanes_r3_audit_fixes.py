"""Deterministic unit tests for 110-fc-gateway-lanes-r3 (all 10 remaining findings from 902)."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import request_ready_index as ready_index
from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
)
from agent_py_agent.agent.gateway_parts.request_worker import GatewayInboxScanGate
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loops import (
    _PROJECTION_SITE,
    _RECONCILE_SITE,
    _RECOVERY_IDLE_AUDIT_SECONDS,
    LaneIdle,
    LoopErrorBackoff,
    _DispatcherMaintenanceLanes,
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


class TestGatewayLanesR3AuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "gateway"
        self.paths = gateway_paths_from_root(self.root)
        ensure_gateway_folders(self.paths)
        (self.root / "input_receipts").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_p0_recovery_lane_wait_does_not_crash_on_idle_cap(self) -> None:
        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
        lanes = _DispatcherMaintenanceLanes(dispatcher)
        ticks = 0

        def fake_step() -> float:
            nonlocal ticks
            ticks += 1
            if ticks >= 2:
                lanes._stop.set()
            return LaneIdle(0.75)

        with patch.object(lanes, "_wait_recovery_lane", return_value=False), \
             patch.object(lanes._stop, "wait", return_value=False):
            lanes._run(_PROJECTION_SITE, fake_step)

        self.assertEqual(ticks, 2)

    def test_p1_02_periodic_audit_fires_under_continuous_targeted_wakes_and_heals_inbox_return(self) -> None:
        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
        dispatcher._reconcile_backoff = LoopErrorBackoff()
        dispatcher._inbox_recheck_wait = None
        lanes = _DispatcherMaintenanceLanes(dispatcher)

        fake_now = [100.0]
        audit_flags: list[bool] = []

        def fake_monotonic() -> float:
            return fake_now[0]

        def fake_step() -> float:
            audit_flags.append(lanes._reconcile_step_audit_due)
            lanes._reconcile_step_full_checked = False
            if len(audit_flags) >= 4:
                lanes._stop.set()
            return LaneIdle(0.75)

        def fake_wait(site, wait, database, wake, before) -> bool:
            fake_now[0] += 35.0
            return True

        with patch.object(gateway_loops.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(lanes, "_wait_recovery_lane", side_effect=fake_wait), \
             patch.object(lanes._stop, "wait", return_value=False):
            lanes._run(_RECONCILE_SITE, fake_step)

        self.assertIn(True, audit_flags, f"periodic audit never fired under continuous wakes: {audit_flags}")

        # Verify periodic_audit=True forces skip_inbox=False even with target_ids and inbox_needed=False.
        captured_kwargs: list[dict] = []

        def fake_reconcile_inputs_once(**kwargs):
            captured_kwargs.append(kwargs)
            return {"checked": 0, "errors": 0, "receipt_domain_settled": True}

        dispatcher._reconcile_inputs_once = fake_reconcile_inputs_once
        dispatcher._reconcile_lane_step(
            woken=True,
            target_ids=("gwreq-1",),
            inbox_needed=False,
            periodic_audit=True,
        )
        self.assertEqual(len(captured_kwargs), 1)
        self.assertFalse(captured_kwargs[0]["skip_inbox"])
        self.assertEqual(captured_kwargs[0]["target_ids"], ())

    def test_p1_03_reconcile_lane_startup_first_step_runs_full_scan_even_when_clean(self) -> None:
        index = RecoveryPendingIndex(self.root)
        with index.connect():
            pass
        info = index.path.stat()
        index._note_inproc_clean("receipt", (info.st_dev, info.st_ino))

        # Verify _RequestDispatcher.__init__ initializes _input_reconcile_startup.
        self.assertIn("_input_reconcile_startup", _RequestDispatcher.__init__.__code__.co_names)

        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
        dispatcher._reconcile_backoff = LoopErrorBackoff()
        dispatcher._inbox_recheck_wait = None
        dispatcher._input_reconcile_startup = True

        calls: list[dict] = []

        def fake_reconcile_inputs_once(**kwargs):
            calls.append(kwargs)
            return {"checked": 0, "errors": 0, "receipt_domain_settled": True}

        dispatcher._reconcile_inputs_once = fake_reconcile_inputs_once

        dispatcher._reconcile_lane_step(woken=False)
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0]["skip_inbox"])
        self.assertFalse(calls[0]["skip_receipts"])
        self.assertEqual(calls[0]["target_ids"], ())
        self.assertFalse(dispatcher._input_reconcile_startup)

        # Second step should now take the in-proc clean fast-path.
        wait2 = dispatcher._reconcile_lane_step(woken=False)
        self.assertIsInstance(wait2, LaneIdle)
        self.assertEqual(len(calls), 1)

    def test_p1_04_db_replacement_invalidates_inproc_pending_debt(self) -> None:
        index = RecoveryPendingIndex(self.root)
        _write_receipt(self.paths, "gwreq-old", state="active_pending")
        self.assertEqual(index.inproc_pending_state("receipt"), (True, ("gwreq-old",)))

        # Replace gateway kept DB with a brand-new empty DB file (different inode).
        fresh_root = Path(self._tmp.name) / "fresh_gateway"
        fresh_paths = gateway_paths_from_root(fresh_root)
        ensure_gateway_folders(fresh_paths)
        kept_files.enable_gateway_on_startup(fresh_root)
        kept_files.close_connections(fresh_root, scope="gateway")

        db_path = kept_files.db_path_for_root(self.root, "gateway")
        fresh_db = kept_files.db_path_for_root(fresh_root, "gateway")
        replacement = db_path.with_suffix(".sqlite3.replacement")
        replacement.write_bytes(fresh_db.read_bytes())
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
        os.replace(replacement, db_path)

        future_monotonic = time.monotonic() + kept_files.CACHE_TRUST_AGE_SECONDS + 1.0
        with patch.object(kept_files.time, "monotonic", return_value=future_monotonic):
            self.assertEqual(index.inproc_pending_state("receipt", check_identity=True), (False, ()))

    def test_p1_05_stale_clear_cannot_erase_newer_inproc_debt(self) -> None:
        receipt_path = _write_receipt(self.paths, "gwreq-race", state="active_pending")
        v1 = kept_files.stat_file(receipt_path).revision
        # Newer write advances the kept revision before an older clear runs.
        _write_receipt(self.paths, "gwreq-race", state="active_pending")
        v2 = kept_files.stat_file(receipt_path).revision
        self.assertGreater(v2, v1)

        self.assertFalse(kept_files.set_pending_cas(receipt_path, 0, expected_revision=v1))
        self.assertFalse(RecoveryPendingIndex(self.root).acknowledge("receipt", "gwreq-race", v1, "stamp-1"))

        has_debt, debt_ids = RecoveryPendingIndex(self.root).inproc_pending_state("receipt")
        self.assertIs(has_debt, True)
        self.assertIn("gwreq-race", debt_ids)

        self.assertTrue(kept_files.set_pending_cas(receipt_path, 0, expected_revision=v2))
        self.assertEqual(RecoveryPendingIndex(self.root).inproc_pending_state("receipt"), (False, ()))

    def test_p1_06_projection_retry_does_not_loop_and_overflow_falls_back_to_paged_scan(self) -> None:
        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
        dispatcher._terminal_projection_startup = False
        dispatcher._projection_backoff = LoopErrorBackoff()

        full_calls = 0

        def fake_project_terminals_once() -> None:
            nonlocal full_calls
            full_calls += 1

        dispatcher._project_terminals_once = fake_project_terminals_once
        dispatcher._projection_idle_delay = lambda: LaneIdle(0.75)

        with patch.object(dispatcher, "_ack_targeted_terminal_projections", return_value=False):
            dispatcher._projection_lane_step(woken=True, target_ids=("gwreq-fail",))

        self.assertEqual(full_calls, 1)
        self.assertNotIn("_projection_targeted_retry", dispatcher.__dict__)

        # Overflow (>128 targets) must fall back to paged scan instead of silently dropping targets.
        lanes = _DispatcherMaintenanceLanes(dispatcher)
        for i in range(128):
            lanes._projection_targets[f"gwreq-{i:03d}"] = None
        lanes._projection_targets_overflow = True

        received: list[dict] = []

        def fake_lane_step(**kwargs):
            received.append(kwargs)
            return LaneIdle(0.75)

        dispatcher._projection_lane_step = fake_lane_step
        lanes._projection_step()
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["target_ids"], ())
        self.assertTrue(received[0].get("overflow") or received[0].get("periodic_audit"))

    def test_p1_07_targeted_dispatch_respects_page_limit(self) -> None:
        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())

        seen_terminal_lens: list[int] = []

        def fake_versions(self_idx, kind, keys):
            seen_terminal_lens.append(len(tuple(keys)))
            return ()

        with patch.object(RecoveryPendingIndex, "versions", fake_versions):
            dispatcher._ack_targeted_terminal_projections(tuple(f"gwreq-{i}" for i in range(40)))
        self.assertEqual(seen_terminal_lens, [16])

        seen_receipt_lens: list[int] = []

        def fake_receipt_versions(self_idx, kind, keys):
            seen_receipt_lens.append(len(tuple(keys)))
            return ()

        with patch.object(RecoveryPendingIndex, "versions", fake_receipt_versions):
            delivery.reconcile_gateway_input_receipts(
                self.paths,
                SimpleNamespace(config=SimpleNamespace()),
                limit=5,
                target_ids=tuple(f"gwreq-{i}" for i in range(20)),
            )
        self.assertEqual(seen_receipt_lens, [5])

    def test_p1_08_external_inbox_enqueue_breaks_managed_mtime_chain(self) -> None:
        while ready_index.reconcile_ready_slice(self.paths.inbox):
            pass

        # External writer drops a file directly into inbox without going through pending_ready_change.
        ext_path = self.paths.inbox / "ext-001.json"
        ext_path.write_text(json.dumps({"id": "ext-001", "kind": "ask", "goal": "ext"}), encoding="utf-8")
        # Ensure directory mtime changes visibly even on coarse filesystems.
        ext_mtime = self.paths.inbox.stat().st_mtime_ns + 1_000_000
        os.utime(self.paths.inbox, ns=(ext_mtime, ext_mtime))

        # Now a managed write happens for a different file.
        managed_path = self.paths.inbox / "managed-002.json"
        payload = {"id": "managed-002", "kind": "ask", "goal": "managed", "created_at": 1.0}
        with ready_index.pending_ready_change(managed_path, payload):
            managed_path.write_text(json.dumps(payload), encoding="utf-8")

        current_mtime = self.paths.inbox.stat().st_mtime_ns
        self.assertFalse(ready_index.is_inbox_managed_clean(self.paths.inbox, current_mtime))

    def test_p2_01_dispatch_page_rechecks_folders_when_recheck_due(self) -> None:
        gate = GatewayInboxScanGate()
        gate.note_folders_ensured()
        gate._folders_checked_at = 0.0

        with patch.object(request_worker, "ensure_gateway_folders") as mocked_ensure:
            request_worker._recheck_idle_folders(self.paths, gate)
        self.assertEqual(mocked_ensure.call_count, 1)

    def test_p2_02_unregister_last_ready_waker_cleans_inproc_state(self) -> None:
        key = str(self.paths.inbox)
        unregister = ready_index.register_ready_dirty_waker(self.paths.inbox, lambda: None)
        with ready_index._COALESCED_LOCK:
            ready_index._INPROC_READY_MANAGED_MTIME[key] = 12345
            ready_index._INPROC_READY_SETTLED_AUDIT[key] = (1.0, None, "0:0:0")
            ready_index._INPROC_READY_DIRTY.add(key)

        unregister()

        with ready_index._COALESCED_LOCK:
            self.assertNotIn(key, ready_index._INPROC_READY_MANAGED_MTIME)
            self.assertNotIn(key, ready_index._INPROC_READY_SETTLED_AUDIT)
            self.assertNotIn(key, ready_index._INPROC_READY_DIRTY)


if __name__ == "__main__":
    unittest.main()
