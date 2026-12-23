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
    _RECONCILE_SITE,
    LaneIdle,
    LoopErrorBackoff,
    _DispatcherMaintenanceLanes,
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


if __name__ == "__main__":
    unittest.main()
