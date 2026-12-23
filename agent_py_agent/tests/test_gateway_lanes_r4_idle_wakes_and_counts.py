"""Deterministic behavior and call-count tests for 115-fc-gateway-lanes-r4."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
    publishing_terminal_projection,
    register_recovery_target_waker,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loops import (
    LaneIdle,
    LoopErrorBackoff,
    _DispatcherMaintenanceLanes,
    _LinuxRecoveryWaiter,
    _RECONCILE_SITE,
    _RequestDispatcher,
)


class TestGatewayLanesR4IdleWakesAndCounts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "gateway"
        self.paths = gateway_paths_from_root(self.root)
        ensure_gateway_folders(self.paths)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_publishing_terminal_projection_coalesces_wake_and_locks_zero_full_repairs(self) -> None:
        received: list[str] = []
        unregister = register_recovery_target_waker(self.root, "terminal", received.append)
        try:
            rid = "gwreq-coalesced-001"
            canonical = self.paths.terminal / f"{rid}.json"
            response = {"id": rid, "ok": True, "status": "completed", "answer": "done"}
            payload = {
                "id": rid,
                "schema_version": "gateway_terminal_request.v1",
                "turn_phase": "closed",
                "ok": True,
                "status": "completed",
                "terminal_response": response,
            }
            with publishing_terminal_projection(self.root, rid):
                write_json_file_atomic(canonical, payload, durability="terminal")
                # Crash-safe: pending=1 is already durably recorded before publish exits,
                # while premature waker firing is suppressed until marker publish completes.
                self.assertEqual(received, [])
                rows = RecoveryPendingIndex(self.root).versions("terminal", (rid,))
                self.assertEqual([(k, p) for k, _v, p in rows], [(rid, 1)])

                write_json_file_atomic(self.paths.done / f"{rid}.json", payload)
                display = recovery.gateway_terminal_response_projection(self.paths, rid, response)
                recovery.publish_terminal_response_projection(self.paths, rid, display)
                recovery.mark_gateway_terminal_projection_complete(self.paths, rid, response)

            self.assertEqual(received, [rid])

            dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
            dispatcher.paths = self.paths
            dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
            dispatcher._terminal_projection_startup = False
            dispatcher._projection_backoff = LoopErrorBackoff()

            full_repairs: list[int] = []
            with patch.object(
                gateway_loops,
                "repair_gateway_terminal_projections",
                side_effect=lambda *a, **kw: full_repairs.append(1) or (0, []),
            ):
                wait = dispatcher._projection_lane_step(woken=True, target_ids=(rid,))

            self.assertIsInstance(wait, LaneIdle)
            self.assertEqual(len(full_repairs), 0)
            rows_after = RecoveryPendingIndex(self.root).versions("terminal", (rid,))
            self.assertEqual([(k, p) for k, _v, p in rows_after], [(rid, 0)])
        finally:
            unregister()

    def test_publishing_terminal_projection_still_wakes_and_repairs_on_error(self) -> None:
        received: list[str] = []
        unregister = register_recovery_target_waker(self.root, "terminal", received.append)
        try:
            rid = "gwreq-partial-002"
            canonical = self.paths.terminal / f"{rid}.json"
            with self.assertRaises(RuntimeError):
                with publishing_terminal_projection(self.root, rid):
                    write_json_file_atomic(canonical, {"id": rid}, durability="terminal")
                    raise RuntimeError("simulated marker failure")
            self.assertEqual(received, [rid])
        finally:
            unregister()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux inotify waiter")
    def test_linux_waiter_spends_zero_stats_when_quiet_and_discovers_external_write(self) -> None:
        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
        dispatcher._reconcile_backoff = LoopErrorBackoff()
        dispatcher._inbox_recheck_wait = None
        dispatcher._input_reconcile_startup = False
        lanes = _DispatcherMaintenanceLanes(dispatcher)

        wake = lanes._reconcile_wake
        waiter = _LinuxRecoveryWaiter.create(self.paths, _RECONCILE_SITE, wake)
        self.assertIsNotNone(waiter)
        assert waiter is not None
        lanes._linux_waiters[_RECONCILE_SITE] = waiter
        try:
            # 1. Quiet wait: mock poller.poll + monotonic advance so zero wall-clock sleep occurs,
            #    and lock stat/lstat count to 0 during arm() + wait().
            waiter.arm()
            stat_calls: list[str] = []
            orig_stat, orig_lstat = os.stat, os.lstat
            fake_clock = [100.0]

            def fake_poll(_timeout_ms: int):
                fake_clock[0] += 30.0
                return []

            with patch.object(waiter._poller, "poll", side_effect=fake_poll), \
                 patch.object(gateway_loops.time, "monotonic", side_effect=lambda: fake_clock[0]), \
                 patch("os.stat", side_effect=lambda *a, **kw: (stat_calls.append("stat"), orig_stat(*a, **kw))[1]), \
                 patch("os.lstat", side_effect=lambda *a, **kw: (stat_calls.append("lstat"), orig_lstat(*a, **kw))[1]):
                waiter.arm()
                woken = lanes._wait_recovery_lane(_RECONCILE_SITE, 25.0, None, wake, None)

            self.assertFalse(woken)
            self.assertEqual(stat_calls, [])

            # 2. External process creates missing input_receipts/ and drops a receipt without in-proc notice.
            index = RecoveryPendingIndex(self.root)
            with index.connect():
                pass
            info = index.path.stat()
            index._note_inproc_clean("receipt", (info.st_dev, info.st_ino))
            waiter.arm()

            def external_drop_on_poll(_timeout_ms: int):
                receipts_dir = self.root / "input_receipts"
                receipts_dir.mkdir(parents=True, exist_ok=True)
                prepared = {
                    "id": "ext-req-1",
                    "kind": "ask",
                    "goal": "external",
                    "metadata": {"client_input_digest": "digest-ext-req-1"},
                }
                rec = delivery.GatewayInputReceipt(
                    request_id="ext-req-1",
                    client_input_digest=delivery._prepared_request_digest(prepared),
                    client_message_id="ext-req-1",
                    state="consumed",
                    prepared_request=prepared,
                    prepared_payload_digest=delivery._prepared_payload_digest(prepared),
                    guidance_dedupe_key="ext-req-1",
                )
                # Write directly without write_json_file_atomic / record_canonical_change to simulate external writer.
                (receipts_dir / "ext-req-1.json").write_text(json.dumps(rec.to_dict()), encoding="utf-8")
                return [(waiter._ifd, 1)]

            with patch.object(waiter._poller, "poll", side_effect=external_drop_on_poll):
                woken_ext = lanes._wait_recovery_lane(_RECONCILE_SITE, 60.0, None, wake, None)

            self.assertTrue(woken_ext)
            self.assertTrue(lanes._reconcile_external_wake)
            self.assertEqual(index.inproc_pending_state("receipt"), (None, ()))
        finally:
            lanes._linux_waiters.pop(_RECONCILE_SITE, None)
            waiter.close()


if __name__ == "__main__":
    unittest.main()
