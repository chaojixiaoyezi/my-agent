"""Deterministic behavior and call-count tests for 115-fc-gateway-lanes-r4 and 129-fc-lanes-r5."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.gateway_parts import inbox_fairness, recovery
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
    publishing_terminal_projection,
    register_recovery_target_waker,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loops import (
    _PROJECTION_SITE,
    _RECONCILE_SITE,
    _RECOVERY_OBSERVE_SECONDS,
    LaneIdle,
    LoopErrorBackoff,
    _DispatcherMaintenanceLanes,
    _RequestDispatcher,
)
from agent_py_agent.tests.kept_helpers import kept_exists, put_kept


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.flag = False
        self.on_wait = None

    def monotonic(self) -> float:
        return self.now

    time = monotonic

    def set(self) -> None:
        self.flag = True

    def is_set(self) -> bool:
        return self.flag

    def clear(self) -> None:
        self.flag = False

    def wait(self, seconds: float) -> bool:
        if self.on_wait is not None and not self.flag:
            self.on_wait(seconds)
        if not self.flag and seconds > 0:
            self.now += seconds
        return self.flag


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
                self.assertEqual(received, [])
                write_json_file_atomic(self.paths.done / f"{rid}.json", payload)
                display = recovery.gateway_terminal_response_projection(self.paths, rid, response)
                recovery.publish_terminal_response_projection(self.paths, rid, display)
                recovery.mark_gateway_terminal_projection_complete(self.paths, rid, response)

            # Normal closeout commits in one transaction: no pending debt and no wake.
            self.assertEqual(received, [])
            index = RecoveryPendingIndex(self.root)
            self.assertEqual(index.inproc_pending_state("terminal"), (False, ()))
            rows_after = index.versions("terminal", (rid,))
            self.assertEqual([(k, p) for k, _v, p in rows_after], [(rid, 0)])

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
                wait = dispatcher._projection_lane_step(woken=True)

            self.assertIsInstance(wait, LaneIdle)
            self.assertEqual(len(full_repairs), 0)
        finally:
            unregister()

    def test_publishing_terminal_projection_still_wakes_and_repairs_on_error(self) -> None:
        received: list[str] = []
        unregister = register_recovery_target_waker(self.root, "terminal", received.append)
        try:
            rid = "gwreq-partial-002"
            canonical = self.paths.terminal / f"{rid}.json"
            response = {"id": rid, "ok": True, "status": "completed", "answer": "done"}
            payload = recovery._terminal_gateway_request_payload(
                rid,
                {"id": rid, "kind": "ask", "prompt": "hi"},
                response,
            )

            dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
            dispatcher.paths = self.paths
            dispatcher.bootstrap_agent = SimpleNamespace(
                config=SimpleNamespace(retention_scan_slice_entries=64, retention_scan_slice_ms=500),
            )
            dispatcher._commit_background_segment = lambda operation, watermark: operation()
            dispatcher._terminal_projection_startup = True
            dispatcher._projection_backoff = LoopErrorBackoff()

            lanes = _DispatcherMaintenanceLanes(dispatcher)
            clock = _FakeClock(start=100.0)
            lanes._projection_wake = clock
            orig_stop_wait = lanes._stop.wait
            stop_wait_calls = 0

            def fake_stop_wait_guarded(seconds=None):
                nonlocal stop_wait_calls
                stop_wait_calls += 1
                if lanes._stop.is_set() or stop_wait_calls > 1000 or clock.now >= 400.0:
                    lanes._stop.set()
                    clock.set()
                    return True
                if seconds and seconds > 0:
                    clock.now += seconds
                return False

            lanes._stop.wait = fake_stop_wait_guarded

            idle_skips = 0
            planted_at: list[float] = []
            repaired_events: list[tuple[float, int]] = []
            repair_calls: list[tuple[float, int, list[str]]] = []
            orig_repair = gateway_loops.repair_gateway_terminal_projections
            orig_step = lanes._projection_step

            def spy_step():
                nonlocal idle_skips
                wait = orig_step()
                if not dispatcher._terminal_projection_startup and not lanes._projection_step_full_checked:
                    idle_skips += 1
                return wait

            def spy_repair(*args, **kwargs):
                kwargs["deadline"] = None
                projected, errors = orig_repair(*args, **kwargs)
                repair_calls.append((clock.now, projected, list(errors)))
                if projected > 0:
                    repaired_events.append((clock.now, projected))
                return projected, errors

            def on_wait(_seconds):
                if clock.now >= 400.0:
                    lanes._stop.set()
                    clock.set()
                    return
                if not dispatcher._terminal_projection_startup and idle_skips >= 1 and not planted_at:
                    put_kept(canonical, payload)
                    kept_files.set_pending_cas(canonical, 1)
                    planted_at.append(clock.now)
                elif planted_at and clock.now >= planted_at[0] + _RECOVERY_OBSERVE_SECONDS * 2.5:
                    lanes._stop.set()
                    clock.set()

            clock.on_wait = on_wait
            with (
                patch.object(gateway_loops, "time", clock),
                patch.object(gateway_loops, "repair_gateway_terminal_projections", side_effect=spy_repair),
            ):
                lanes._run(_PROJECTION_SITE, spy_step)
            lanes._stop.wait = orig_stop_wait

            self.assertEqual(received, [])
            self.assertTrue(planted_at, f"unsettled terminal debt should have been planted (idle_skips={idle_skips}, clock={clock.now})")
            self.assertEqual(
                len(repaired_events),
                1,
                f"expected exactly one repair, got {repaired_events}; repair_calls={repair_calls}",
            )
            self.assertEqual(repaired_events[0][1], 1)
            elapsed = repaired_events[0][0] - planted_at[0]
            self.assertGreaterEqual(elapsed, 0.0)
            self.assertLessEqual(elapsed, _RECOVERY_OBSERVE_SECONDS + 2.0)
            self.assertTrue(kept_exists(self.paths.done / f"{rid}.json"))
            rows_after = RecoveryPendingIndex(self.root).versions("terminal", (rid,))
            self.assertEqual([(k, p) for k, _v, p in rows_after], [(rid, 0)])
        finally:
            unregister()

    def test_external_process_receipt_between_ticks_processed_within_one_second(self) -> None:
        receipt_dir = self.root / "input_receipts"
        receipt_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = receipt_dir / "ext-rcpt-001.json"

        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(
            config=SimpleNamespace(retention_scan_slice_entries=64, retention_scan_slice_ms=500),
        )
        dispatcher._commit_background_segment = lambda operation, watermark: operation()
        dispatcher._input_reconcile_startup = True
        dispatcher._reconcile_backoff = LoopErrorBackoff()

        lanes = _DispatcherMaintenanceLanes(dispatcher)
        clock = _FakeClock(start=100.0)
        lanes._reconcile_wake = clock
        orig_stop_wait = lanes._stop.wait
        stop_wait_calls = 0

        def fake_stop_wait(seconds=None):
            nonlocal stop_wait_calls
            stop_wait_calls += 1
            if lanes._stop.is_set() or stop_wait_calls > 1000 or clock.now >= 400.0:
                lanes._stop.set()
                clock.set()
                return True
            if seconds and seconds > 0:
                clock.now += seconds
            return False

        lanes._stop.wait = fake_stop_wait

        idle_skips = 0
        written_at: list[float] = []
        seen_at: list[float] = []
        seen_paths: list[Path] = []
        orig_settle = delivery._settle_receipt_page
        orig_reconcile = gateway_loops.reconcile_gateway_input_receipts
        orig_step = lanes._reconcile_step

        def spy_step():
            nonlocal idle_skips
            wait = orig_step()
            if not dispatcher._input_reconcile_startup and not lanes._reconcile_step_full_checked:
                idle_skips += 1
            return wait

        def spy_reconcile(*args, **kwargs):
            kwargs["deadline"] = None
            return orig_reconcile(*args, **kwargs)

        def spy_settle(paths, agent, page, summary, *args, **kwargs):
            for item in page:
                seen_paths.append(item)
                if item == receipt_path:
                    seen_at.append(clock.now)
            return orig_settle(paths, agent, page, summary, *args, **kwargs)

        def on_wait(_seconds):
            if clock.now >= 400.0:
                lanes._stop.set()
                clock.set()
                return
            if not dispatcher._input_reconcile_startup and idle_skips >= 1 and not written_at:
                subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import pathlib, sys; "
                            "from agent_py_agent.agent.user_space import kept_files; "
                            "from agent_py_agent.agent.gateway_parts import input_delivery_service as d; "
                            "from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic; "
                            "kept_files.declare_writable_process(); "
                            "p = pathlib.Path(sys.argv[1]); "
                            "prep = {'id': 'ext-rcpt-001', 'kind': 'ask', 'goal': 'ext', 'metadata': {'client_input_digest': 'dig-ext-001'}}; "
                            "r = d.GatewayInputReceipt(request_id='ext-rcpt-001', client_input_digest=d._prepared_request_digest(prep), "
                            "client_message_id='ext-rcpt-001', state='consumed', prepared_request=prep, "
                            "prepared_payload_digest=d._prepared_payload_digest(prep), guidance_dedupe_key='ext-rcpt-001'); "
                            "write_json_file_atomic(p, r.to_dict()); "
                            "kept_files.set_pending_cas(p, 1)"
                        ),
                        str(receipt_path),
                    ],
                    check=True,
                )
                written_at.append(clock.now)
            elif written_at and clock.now >= written_at[0] + _RECOVERY_OBSERVE_SECONDS * 2.5:
                lanes._stop.set()
                clock.set()

        clock.on_wait = on_wait
        with (
            patch.object(gateway_loops, "time", clock),
            patch.object(inbox_fairness, "reconcile_gateway_inbox", return_value=None),
            patch.object(gateway_loops, "reconcile_gateway_input_receipts", side_effect=spy_reconcile),
            patch.object(delivery, "_settle_receipt_page", side_effect=spy_settle),
        ):
            lanes._run(_RECONCILE_SITE, spy_step)
        lanes._stop.wait = orig_stop_wait

        self.assertTrue(
            written_at,
            f"external subprocess should have written between two idle ticks (idle_skips={idle_skips}, clock={clock.now})",
        )
        self.assertEqual(seen_paths.count(receipt_path), 1, f"expected receipt to be seen once, got {seen_paths}")
        elapsed = seen_at[0] - written_at[0]
        self.assertGreaterEqual(elapsed, 0.0)
        self.assertLessEqual(elapsed, _RECOVERY_OBSERVE_SECONDS + 2.0)

    def test_90s_audit_fallback_runs_real_full_check_without_directory_stamp(self) -> None:
        (self.root / "input_receipts").mkdir(parents=True, exist_ok=True)

        dispatcher = _RequestDispatcher.__new__(_RequestDispatcher)
        dispatcher.paths = self.paths
        dispatcher.bootstrap_agent = SimpleNamespace(
            config=SimpleNamespace(retention_scan_slice_entries=64, retention_scan_slice_ms=500),
        )
        dispatcher._commit_background_segment = lambda operation, watermark: operation()
        dispatcher._input_reconcile_startup = True
        dispatcher._reconcile_backoff = LoopErrorBackoff()

        lanes = _DispatcherMaintenanceLanes(dispatcher)
        clock = _FakeClock(start=100.0)
        lanes._reconcile_wake = clock
        lanes._recovery_idle_stamp = lambda site: (("frozen",),)
        lanes._recovery_database_stamp = lambda site: (("frozen_db",),)

        orig_stop_wait = lanes._stop.wait

        def fake_stop_wait(seconds=None):
            if lanes._stop.is_set():
                return True
            if seconds and seconds > 0:
                clock.now += seconds
            return False

        lanes._stop.wait = fake_stop_wait

        full_check_times: list[float] = []
        idle_skips = 0
        post_idle_full_checks: list[float] = []
        orig_reconcile = gateway_loops.reconcile_gateway_input_receipts
        orig_step = lanes._reconcile_step

        def spy_step():
            nonlocal idle_skips
            wait = orig_step()
            if not dispatcher._input_reconcile_startup and not lanes._reconcile_step_full_checked:
                idle_skips += 1
            return wait

        def spy_reconcile(*args, **kwargs):
            kwargs["deadline"] = None
            result = orig_reconcile(*args, **kwargs)
            if not kwargs.get("target_ids"):
                if idle_skips >= 2:
                    post_idle_full_checks.append(clock.now)
                    lanes._stop.set()
                    clock.set()
                else:
                    full_check_times.append(clock.now)
            return result

        def stop_if_overdue(_seconds):
            if clock.now >= 250.0:
                lanes._stop.set()
                clock.set()

        clock.on_wait = stop_if_overdue

        with (
            patch.object(gateway_loops, "time", clock),
            patch.object(inbox_fairness, "reconcile_gateway_inbox", return_value=None),
            patch.object(gateway_loops, "reconcile_gateway_input_receipts", side_effect=spy_reconcile),
        ):
            lanes._run(_RECONCILE_SITE, spy_step)

        lanes._stop.wait = orig_stop_wait
        self.assertTrue(full_check_times, "initial full check should have completed")
        self.assertFalse(dispatcher._input_reconcile_startup, "startup should have settled into idle")
        self.assertGreaterEqual(idle_skips, 2, "lane should have skipped multiple idle ticks before 90s audit")
        self.assertTrue(
            post_idle_full_checks,
            f"expected 90s fallback audit to run a real full check after idle, got none (clock={clock.now})",
        )
        elapsed = post_idle_full_checks[0] - full_check_times[-1]
        self.assertGreaterEqual(elapsed, 89.0)
        self.assertLessEqual(elapsed, 91.0)


if __name__ == "__main__":
    unittest.main()
