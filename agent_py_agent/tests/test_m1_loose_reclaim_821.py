"""本地合法终态、迟到的第二位正常写者和启动时尚未写完的投影。"""
from __future__ import annotations

import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.gateway_parts import recovery, request_worker
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.terminal_closeout_due import closeout_watermark
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_r5_terminal_projection_recovery import _archive
from agent_py_agent.tests.test_wave_s_terminal_loose_grace import _complete, _start


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture
def paths(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "owners/local/main/workspace/runtime/services/gateway")
    ensure_gateway_folders(paths)
    return paths


@pytest.mark.parametrize("grace", [60.0, 0.0])
def test_two_ordinary_terminal_publishers_do_not_rewrite_the_verified_generation(paths, monkeypatch, grace):
    _start(paths, grace)
    _complete(paths, "previous", time.time())
    rid = "ordinary-failed"
    canonical = _archive(paths, rid, ok=False)
    outcome = recovery.read_json_file_report(canonical).payload["terminal_response"]
    response = paths.responses / canonical.name
    entered, release = threading.Event(), threading.Event()
    original_read = recovery.read_json_snapshot
    observed = []
    verify = segments._verify_publication

    def read(path, **kw):
        report = original_read(path, **kw)
        if (path == response and threading.current_thread().name.startswith("late-receipt")
                and not report.payload and not entered.is_set()):
            entered.set()
            release.wait()
        return report

    def verify_and_record(*args):
        try:
            return verify(*args)
        except DataCorruptionError as error:
            observed.append((str(error), error.invariant))
            raise

    monkeypatch.setattr(recovery, "read_json_snapshot", read)
    monkeypatch.setattr(segments, "_verify_publication", verify_and_record)
    with ThreadPoolExecutor(1, thread_name_prefix="late-receipt") as pool:
        pending = pool.submit(request_worker._publish_claimed_terminal_projections, paths, rid, outcome)
        try:
            assert entered.wait(5), "迟到的真实写者未到读口"
            recovery._project_recovered_terminal_response(paths, rid, True)
            hot_before = response.stat().st_mtime_ns if response.exists() else None
            stamp = segments.lookup_gateway_terminal_segment(paths, "responses", canonical.name, stamp_only=True)
            assert stamp is not None, "另一位正常写者没有真正发表冷件"
            if grace:
                assert hot_before == stamp["mtime_ns"]
        finally:
            release.set()
        pending.result()
    hot_after = response.stat().st_mtime_ns if response.exists() else None
    segments.pack_completed_gateway_terminal(paths, "next-cleanup", now=time.time() + grace + 1)
    assert (hot_after, observed, response.exists(), canonical.exists()) == (hot_before, [], False, False), (
        f"grace={grace} before={hot_before} after={hot_after} verify={observed} "
        f"hot_response={response.exists()} hot_canonical={canonical.exists()}"
    )
    assert segments.lookup_gateway_terminal_segment(paths, "responses", canonical.name, stamp_only=True) == stamp
    assert not response.with_suffix(".json.lock").exists()
    assert recovery.read_json_file_report(response).payload == outcome


@pytest.mark.parametrize("response_written", [False, True])
def test_startup_waits_for_genuine_projection_then_uses_the_original_queue(paths, response_written):
    rid = "pending-at-startup"
    canonical = _archive(paths, rid, ok=False)
    if response_written:
        outcome = recovery.read_json_file_report(canonical).payload["terminal_response"]
        projection = recovery.gateway_terminal_response_projection(paths, rid, outcome)
        recovery.publish_terminal_response_projection(paths, rid, projection)
    assert (paths.responses / canonical.name).exists() is response_written
    _start(paths, 60.0)
    queue = segments._terminal_loose_roots[paths.root]
    assert canonical.name in queue.names
    segments.pack_completed_gateway_terminal(paths, "next-during-write")
    kept_until_commit = canonical.name in queue.names
    assert canonical.exists() and (paths.responses / canonical.name).exists() is response_written
    recovery._project_recovered_terminal_response(paths, rid, True)
    segments.pack_completed_gateway_terminal(paths, "next-after-commit", now=time.time() + 61)
    assert kept_until_commit and not canonical.exists() and not (paths.responses / canonical.name).exists()
    assert recovery.read_json_file_report(canonical).payload["status"] == "failed"


def test_rejected_original_kept_status_reason_opaque_request_id_and_existing_sweep(paths, caplog):
    _start(paths, 60.0)
    rid = "private-synthetic-fixture-name"
    canonical = _archive(paths, rid)
    recovery._project_recovered_terminal_response(paths, rid, True)
    response = paths.responses / canonical.name
    originals = canonical.read_bytes(), response.read_bytes()
    reason = "gateway_terminal_record_exceeds_segment_limit"
    label = "loose_kept:" + reason
    before = closeout_watermark()["counts"].get(label, 0)
    now = time.time() + 61
    segments.pack_completed_gateway_terminal(paths, "other-turn", now=now, max_bytes=64)
    assert (canonical.read_bytes(), response.read_bytes()) == originals
    warnings = [r.getMessage() for r in caplog.records if "gateway_terminal_loose_reclaim_rejected" in r.getMessage()]
    counts = closeout_watermark()["counts"].get(label, 0) - before
    digest = hashlib.sha256(rid.encode()).hexdigest()[:16]
    assert warnings == [f"gateway_terminal_loose_reclaim_rejected error_type=ValueError reason={reason} "
                        f"request_hash={digest} action=kept_for_maintenance"]
    assert counts == 1
    report = segments.compact_legacy_gateway_terminal_slice(paths, now=now, max_ms=5000, unlink_grace_seconds=0)
    assert report["complete"] and not report["errors"] and report["unlinked"] >= 2, report
    assert not canonical.exists() and not response.exists()
    assert segments.lookup_gateway_terminal_segment(paths, "responses", canonical.name) == originals[1]
