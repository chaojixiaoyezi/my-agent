"""本地合法终态、迟到的第二位正常写者和启动时尚未写完的投影。"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.gateway_parts import recovery, request_worker
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_r5_terminal_projection_recovery import _archive
from agent_py_agent.tests.test_wave_s_terminal_loose_grace import _complete, _start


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
