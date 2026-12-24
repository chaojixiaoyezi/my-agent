"""通过 Gateway 生产提交、投影和重放读口验证两阶段封段。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.io import (
    gateway_turn_transition,
    read_json_snapshot,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.owner_retention import gateway_terminal_exists
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.response_renderer import read_gateway_terminal_response_file
from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
    compact_legacy_gateway_terminal_slice,
    lookup_runtime_file,
    unpack_segments_to_legacy,
)
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(autouse=True)
def _legacy_loose_layout():
    with kept_files.writable_process_scope(False):
        yield

_COUNT = 301
_NOW = 1770000000
_WEEK = 7 * 86400


@pytest.fixture(params=["local/main", "providers/feishu/users/w4-user"])
def paths(tmp_path, request):
    root = tmp_path / "owners" / request.param / "workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    return gateway_paths_from_root(root)


def _values(paths, key, *, channel=None, completed_at=_NOW):
    user_id = "main" if channel == "local" else "w4-user"
    channel = channel or ("feishu" if "feishu" in paths.root.parts else "local")
    submitted = {"id": key, "kind": "ask", "user_id": user_id, "prompt": "终态回读",
                 "metadata": {"channel": channel, "client_input_digest": key}}
    response = {"id": key, "ok": True, "status": "done", "ended_at": completed_at, "output": key}
    receipt = delivery.GatewayInputReceipt(
        request_id=key, client_input_digest=delivery._prepared_request_digest(submitted),
        client_message_id=key, state="consumed", prepared_request=submitted,
        prepared_payload_digest=delivery._prepared_payload_digest(submitted),
        guidance_dedupe_key=key, target_turn_id=key, updated_at=completed_at,
    )
    return submitted, response, receipt


def _finish(paths, key, *, new, success=True, sealed_stream=False, settlement_pending=False, output=None,
            values=None):
    submitted, response, receipt = _values(paths, key) if values is None else values
    if output is not None:
        response["output"] = output
    if sealed_stream:
        from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions

        submitted.update(GatewayAskExecutionOptions(sealed_chunk_replay=True).to_payload())
        from dataclasses import replace

        receipt = replace(receipt, prepared_request=submitted,
                          client_input_digest=delivery._prepared_request_digest(submitted),
                          prepared_payload_digest=delivery._prepared_payload_digest(submitted))
    if not success:
        response.update(ok=False, status="failed", error="执行失败", error_code="WORKER_FAILURE")
    name = key + ".json"
    terminal = recovery._terminal_gateway_request_payload(key, submitted, response)
    canonical = paths.terminal / name
    target = recovery.gateway_terminal_projection_folder(paths, response)
    if new:
        recovery._commit_gateway_terminal_request(paths, paths.processing / name, target, key, terminal)
    else:
        write_json_file_atomic(canonical, terminal)
        write_json_file_atomic(target / name, terminal)
    write_json_file_atomic(paths.responses / name, response)
    result = {p.relative_to(paths.root).as_posix(): p.read_bytes() for p in (canonical, paths.responses / name)}
    recovery.mark_gateway_terminal_projection_complete(paths, key, response, settlement_pending=settlement_pending)
    receipt_path = delivery.gateway_input_receipt_path(paths, key)
    if new:
        with gateway_turn_transition(paths, key):
            delivery._commit_consumed_input_locked(paths, receipt)
    else:
        write_json_file_atomic(receipt_path, receipt.to_dict())
    from agent_py_agent.agent.common.json_io import serialize_private_json_no_newline
    result[f"input_receipts/{name}"] = serialize_private_json_no_newline(receipt.to_dict()).encode()
    return result


def _pages(paths, now, grace=_WEEK, *, period="day", max_bytes=50 * 1024 * 1024, max_entries=31, unlink_guard=None):
    for _ in range(1000):
        report = compact_legacy_gateway_terminal_slice(paths, now=now, max_entries=max_entries, max_ms=400,
                                                       period=period, max_bytes=max_bytes,
                                                       unlink_grace_seconds=grace, unlink_guard=unlink_guard)
        assert report["scanned_entries"] <= max_entries
        yield report
        if report["complete"]:
            return
    pytest.fail("目录游标未能遍历目标 owner")


def _sweep(paths, now, grace=_WEEK):
    totals = dict(packed=0, unlinked=0)
    for report in _pages(paths, now, grace):
        assert all(entry["path"].endswith("/broken.json") for entry in report["errors"]), report
        for key in totals:
            totals[key] += report[key]
    return totals


def _hot_files(paths):
    return [p for folder in (paths.terminal, paths.responses, paths.root / "input_receipts")
            if folder.exists() for p in folder.rglob("*") if p.is_file()]


def _verify(paths, expected):
    for relative, raw in expected.items():
        directory, name = relative.rsplit("/", 1)
        found = lookup_runtime_file(paths, directory, name)
        assert found.read_bytes() == raw
        assert segments.lookup_gateway_terminal_segment(paths, directory, name) == raw


def test_new_completions_and_index_independent_unpack(paths, record_property):
    paths.processing.mkdir(parents=True)
    with closing(recovery.ProcessingRecoveryScan()) as scan:
        startup = recovery._RecoveryContext(time.time(), 2, 900, True, None, None)
        report = recovery.recover_gateway_processing_slice(paths, scan, startup, limit=128, slice_ms=2000)
        assert not report.load_errors
    expected = {}
    for index in range(_COUNT):
        expected.update(_finish(paths, f"new-{index:04d}", new=True))
    archive_files = [path for path in paths.receipt_archive.rglob("*") if path.is_file()]
    assert len(_hot_files(paths)) == 0
    assert len(list((paths.receipt_archive / "segments").iterdir())) <= 5
    assert len(archive_files) <= 5
    record_property("new_requests", _COUNT)
    record_property("stored_records", len(expected))
    record_property("terminal_loose_files", len(_hot_files(paths)))
    record_property("segment_files", len(list((paths.receipt_archive / "segments").iterdir())))
    record_property("archive_files_including_index_and_locks", len(archive_files))
    _verify(paths, expected)
    key = "new-0000"
    assert gateway_terminal_exists(paths, key + ".json")
    assert read_gateway_terminal_response_file(paths.terminal / (key + ".json"))["output"] == key
    assert read_json_snapshot(paths.responses / (key + ".json")).payload["output"] == key
    assert delivery.read_gateway_input_receipt(paths, key, snapshot_only=True).state == "consumed"
    with segments._segment_index(paths) as db:
        assert db.execute("SELECT is_legacy,count(*) FROM gw_seg_files GROUP BY is_legacy").fetchall() == [(0, 3 * _COUNT)]
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
    kept_files.close_connections(paths.root)
    for suffix in ("", "-wal", "-shm"):
        (paths.root / f"gateway_state.sqlite3{suffix}").unlink(missing_ok=True)
    assert unpack_segments_to_legacy(paths, since_ts=10**10)["restored"] == 0
    assert unpack_segments_to_legacy(paths) == dict(restored=len(expected), unchanged=0, conflicts=0, invalid=0)
    assert unpack_segments_to_legacy(paths) == dict(restored=0, unchanged=len(expected), conflicts=0, invalid=0)
    assert all((paths.root / relative).read_bytes() == raw for relative, raw in expected.items())


def test_legacy_grace_and_terminal_locks(paths, record_property):
    expected = {}
    for index in range(_COUNT):
        expected.update(_finish(paths, f"old-{index:04d}", new=False))
    broken = paths.root / "input_receipts/broken.json"
    broken.write_bytes(b"{")
    active = _finish(paths, "active", new=False)
    write_json_file_atomic(paths.processing / "active.json", {"id": "active"})
    assert _sweep(paths, _NOW) == dict(packed=len(expected), unlinked=0)
    assert _sweep(paths, _NOW + _WEEK - 1) == dict(packed=0, unlinked=0)
    extended_grace = 2 * _WEEK
    assert segments.pack_completed_gateway_terminal(paths, "old-0000", now=_NOW + _WEEK + 1) == (0, 0)
    assert _sweep(paths, _NOW + extended_grace - 1, grace=extended_grace) == dict(packed=0, unlinked=0)
    assert all((paths.root / rel).read_bytes() == raw for rel, raw in expected.items())
    _verify(paths, expected)
    record_property("legacy_files_kept_before_seven_days", sum((paths.root / rel).exists() for rel in expected))
    locked = paths.root / "input_receipts/old-0000.json"
    ready, release = threading.Event(), threading.Event()

    def hold():
        with locked_json_path(locked):
            ready.set()
            release.wait()  # The test's finally ends the hold, not host wall time.

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert ready.wait(600), "holder did not acquire the fixture lock"
        kept = locked.relative_to(paths.root).as_posix()
        remaining = set(expected) - {kept}
        total = empty_sweeps = 0
        # complete closes a traversal, not every physical removal. Each continuation must remove
        # a real member; allow just one no-progress retry, bounding the loop by members + 1.
        for _ in range(len(remaining) + 1):
            unlinked = _sweep(paths, _NOW, grace=0)["unlinked"]
            present = {rel for rel in expected if rel != kept and (paths.root / rel).exists()}
            assert present <= remaining and unlinked == len(remaining) - len(present)
            assert locked.read_bytes() == expected[kept]
            total += unlinked
            remaining = present
            if not remaining:
                break
            empty_sweeps += unlinked == 0
            assert empty_sweeps <= 1, f"no physical progress; {len(remaining)} eligible files remain"
        assert total == len(expected) - 1 and not remaining
    finally:
        release.set()
        thread.join()
    assert _sweep(paths, _NOW + _WEEK)["unlinked"] == 1
    assert all(not (paths.root / rel).exists() for rel in expected)
    record_property("eligible_legacy_files_remaining", sum((paths.root / rel).exists() for rel in expected))
    assert broken.read_bytes() == b"{"
    assert all((paths.root / rel).read_bytes() == raw for rel, raw in active.items())
    _verify(paths, expected)
    assert unpack_segments_to_legacy(paths, since_ts=_NOW)["restored"] == len(expected)


def test_restart_after_partial_retirement_and_old_sweeper(paths, monkeypatch):
    from agent_py_agent.agent.gateway_parts import owner_retention, runtime_file_retention

    expected = _finish(paths, "restart", new=False)
    assert _sweep(paths, _NOW)["packed"] == 3
    # 同一 owner 的旧维护片不能用文件年龄提前移走回滚副本。
    runtime_file_retention.archive_terminal_slice(paths, directory="input_receipts", before=_NOW + 1,
                                                  max_entries=128, max_bytes=2**20, max_ms=500)
    owner_retention.seal_gateway_receipts_slice(paths, before=_NOW + 1, max_entries=128, max_ms=500)
    assert all((paths.root / rel).read_bytes() == raw for rel, raw in expected.items())
    remove = segments._remove_verified

    def interrupted(owner, parts, source):
        if parts[:2] == ("requests", "terminal"):
            raise OSError("test interrupted before canonical unlink")
        return remove(owner, parts, source)

    with monkeypatch.context() as fault:
        fault.setattr(segments, "_remove_verified", interrupted)
        reports = list(_pages(paths, _NOW + _WEEK))
        assert any(report["errors"] for report in reports)
    assert not (paths.responses / "restart.json").exists()
    assert (paths.terminal / "restart.json").is_file()
    assert _sweep(paths, _NOW + _WEEK)["unlinked"] == 1
    assert recovery._terminal_projection_marker_matches(paths, paths.terminal / "restart.json")
    _verify(paths, expected)


def test_changed_hot_corrupt_segment_and_utc_rotation(paths):
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    first = _finish(paths, "first", new=False)
    _finish(paths, "second", new=False)
    reports = list(_pages(paths, _NOW, period="week", max_bytes=5200))
    assert all(not report["errors"] for report in reports), reports
    files = list((paths.receipt_archive / "segments").glob("week-*.jsonl"))
    assert len(files) >= 2 and all(0 < path.stat().st_size <= 5200 for path in files)
    hot = paths.root / "input_receipts/first.json"
    hot.write_bytes(first["input_receipts/first.json"] + b" ")
    bad = paths.root / "input_receipts/second.json"
    with segments._segment_index(paths) as db:
        segment, offset = db.execute("SELECT segment,offset FROM gw_seg_files WHERE directory=? AND name=?",
                                     ("input_receipts", bad.name)).fetchone()
    with (paths.receipt_archive / "segments" / segment).open("r+b") as stream:
        stream.seek(offset)
        stream.write(b"!")
    reports = list(_pages(paths, _NOW + _WEEK))
    assert {entry["path"] for report in reports for entry in report["errors"]} == {
        "input_receipts/first.json", "input_receipts/second.json",
    }
    assert hot.exists() and bad.exists()
    assert lookup_runtime_file(paths, "input_receipts", bad.name) == bad
    with pytest.raises(DataCorruptionError):
        segments.lookup_gateway_terminal_segment(paths, "input_receipts", bad.name)
    result = unpack_segments_to_legacy(paths)
    assert result["conflicts"] == result["invalid"] == 1


def test_sealed_http_poll_and_receipt_lookup(paths, tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.auth.manager import AuthManager
    from agent_py_agent.agent.auth.middleware import AuthMiddleware
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.io import lookup_gateway_receipt_bytes
    from agent_py_agent.agent.gateway_parts.local_client_token import ensure_local_client_credential
    from agent_py_agent.tests.test_scale_s7_gateway_sealer_anchor_and_optin import _get

    _sweep(paths, _NOW)
    _finish(paths, "wire", new=True)
    credential = ensure_local_client_credential(tmp_path)
    auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True))
    auth.set_local_client_credential(credential)
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=tmp_path, owner_home_dir=paths.root.parent.parent))
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth))
    server.start()
    try:
        port = server.server.server_address[1]
        status, result = _get(port, "/result/wire", credential)
        assert status == 200 and result["status"] == "done", result
        status, result = _get(port, "/input-status/wire", credential)
        assert status == 200 and result["request_id"] == "wire", result
    finally:
        server.stop()
    assert lookup_gateway_receipt_bytes(paths.responses / "wire.json") is not None
    assert _hot_files(paths) == []


def test_inflight_new_input_packs_on_settlement_and_replay(paths):
    from dataclasses import replace

    _sweep(paths, _NOW)
    _, _, receipt = _values(paths, "late-input")
    path = delivery.gateway_input_receipt_path(paths, receipt.request_id)
    write_json_file_atomic(path, replace(receipt, state="active_pending").to_dict())
    claim = paths.processing / path.name
    write_json_file_atomic(claim, {"id": receipt.request_id})
    with gateway_turn_transition(paths, receipt.request_id):
        delivery._commit_consumed_input_locked(paths, receipt)
    assert path.is_file() and segments.lookup_gateway_terminal_segment(paths, "input_receipts", path.name) is None
    claim.unlink()
    assert _sweep(paths, _NOW)["unlinked"] == 1
    assert not path.exists()
    with gateway_turn_transition(paths, receipt.request_id):
        delivery._commit_consumed_input_locked(paths, replace(receipt, updated_at=_NOW + 1))
    assert not path.exists() and delivery.read_gateway_input_receipt(paths, receipt.request_id) == receipt


def test_uncommitted_tail_keeps_complete_indexed_prefix(paths, monkeypatch):
    _sweep(paths, _NOW)
    _finish(paths, "existing", new=True)
    existing = segments.lookup_gateway_terminal_segment(paths, "responses", "existing.json")
    old = _finish(paths, "retry", new=False)
    now = time.time()
    append = segments._append
    calls = 0

    def fail_second(owner, bucket, tail, frame, limit):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated append failure")
        return append(owner, bucket, tail, frame, limit)

    with monkeypatch.context() as fault:
        fault.setattr(segments, "_append", fail_second)
        with pytest.raises(OSError):
            segments.pack_completed_gateway_terminal(paths, "retry", now=now)
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "retry.json") is None
    assert (paths.terminal / "retry.json").read_bytes() == old["requests/terminal/retry.json"]
    # 只带段去空的回滚目录。未提交的完整前帧也不能被展开成一次完成。
    from shutil import copytree
    rollback = gateway_paths_from_root(paths.root.parent / "rollback")
    copytree(paths.receipt_archive / "segments", rollback.receipt_archive / "segments")
    assert unpack_segments_to_legacy(rollback) == dict(restored=3, unchanged=0, conflicts=0, invalid=0)
    assert not (rollback.terminal / "retry.json").exists()
    assert segments.pack_completed_gateway_terminal(paths, "retry", now=now) == (2, 0)
    assert _sweep(paths, now, grace=0)["unlinked"] == 3
    assert segments.lookup_gateway_terminal_segment(paths, "responses", "existing.json") == existing


def test_large_valid_input_fits_default_segment(paths):
    from dataclasses import replace

    _sweep(paths, _NOW)
    _, _, receipt = _values(paths, "large")
    request = dict(receipt.prepared_request, prompt="a" * (1024 * 1024 + 1024))
    receipt = replace(receipt, prepared_request=request, client_input_digest=delivery._prepared_request_digest(request),
                      prepared_payload_digest=delivery._prepared_payload_digest(request))
    with gateway_turn_transition(paths, receipt.request_id):
        delivery._commit_consumed_input_locked(paths, receipt)
    assert not delivery.gateway_input_receipt_path(paths, receipt.request_id).exists()
    assert delivery.read_gateway_input_receipt(paths, receipt.request_id) == receipt


@pytest.mark.parametrize("directory", ["input_receipts", "requests/terminal"])
def test_legacy_gateway_unlink_rechecks_live_grace_after_publication(paths, directory, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    expected = _finish(paths, "grace-race", new=False)
    assert _sweep(paths, _NOW) == dict(packed=3, unlinked=0)
    selected = threading.Event()
    published = threading.Event()
    verify = segments._verify_publication
    mutex = threading.RLock()
    now = _NOW + 8 * 86400
    current_grace = _WEEK
    authorised = []

    def pause(owner, members, rows):
        verify(owner, members, rows)
        if members[0][0] == directory:
            selected.set()
            assert published.wait(5)

    @contextmanager
    def guard(packed_at):
        with mutex:
            authorised.append(packed_at)
            yield now - packed_at >= current_grace

    monkeypatch.setattr(segments, "_verify_publication", pause)
    with ThreadPoolExecutor(max_workers=1) as worker:
        sweep = worker.submit(lambda: list(_pages(paths, now, unlink_guard=guard)))
        try:
            assert selected.wait(5)
            with mutex:
                current_grace = 30 * 86400
        finally:
            published.set()
        assert all(not report["errors"] for report in sweep.result(timeout=15))
    assert authorised and set(authorised) == {_NOW}
    relatives = (["input_receipts/grace-race.json"] if directory == "input_receipts"
                 else ["requests/terminal/grace-race.json", "responses/grace-race.json"])
    assert all((paths.root / rel).read_bytes() == expected[rel] for rel in relatives)
    current_grace = _WEEK
    assert sum(report["unlinked"] for report in _pages(paths, now, unlink_guard=guard)) == (
        3 if directory == "input_receipts" else 2
    )
    assert all(not (paths.root / rel).exists() for rel in relatives)


def test_terminal_segment_cohort_retirement_at_366_days(paths, record_property):
    from dataclasses import replace
    from hashlib import sha256
    from shutil import copytree

    from agent_py_agent.agent.gateway_parts.io import (
        gateway_lock_retirement_scope,
        release_moved_lock_sidecar,
    )
    from agent_py_agent.agent.gateway_parts.owner_retention import (
        _lookup_legacy_sealed_receipt,
        lookup_sealed_receipt,
    )
    from agent_py_agent.agent.gateway_parts.progress_reader import open_request_progress
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

    cohorts = {}
    for key, success, sealed_stream in (("done", True, True), ("failed", False, True), ("active", True, True),
                                        ("ref", True, True), ("legacy-reader", True, False)):
        _finish(paths, key, new=False, success=success, sealed_stream=sealed_stream)
        folder = paths.done if success else paths.failed
        stream = folder / f"{key}.chunks.jsonl"
        stream.write_bytes(b'{"event":"delta","text":"answer"}\n')
        cohort = folder / f"{key}.json", recovery._terminal_projection_marker_path(paths, key), stream
        cohorts[key] = {path: path.read_bytes() for path in cohort}
    assert _sweep(paths, _NOW, 0) == dict(packed=15, unlinked=15)
    assert sum(page["cohort_unlinked"] for page in _pages(paths, _NOW + _WEEK - 1)) == 0

    # 回放旧索引已经丢失热主件的状态，原主键续点必须找到所有候选。
    with segments._segment_index(paths, write=True) as db, db:
        db.execute("DELETE FROM gw_seg_cohort")
        db.execute("DELETE FROM gw_seg_scan")
    write_json_file_atomic(paths.processing / "active.json", {"id": "active"})
    _finish(paths, "unsettled", new=False, settlement_pending=True)
    unsettled_marker = recovery._terminal_projection_marker_path(paths, "unsettled")
    active_input = replace(_values(paths, "still-active-input")[2], target_turn_id="ref", state="active_pending")
    delivery._write_active_turn_ref(paths, active_input)
    reference = paths.root / "input_receipts" / "by_turn" / sha256(b"ref").hexdigest()
    ref_file = reference / f"{sha256(active_input.request_id.encode()).hexdigest()}.json"
    assert ref_file.is_file()

    aged = _NOW + 366 * 86400
    staged = list(_pages(paths, aged, max_entries=2))
    assert all(not page["errors"] for page in staged), staged
    assert sum(page["cohort_packed"] for page in staged) == 8
    assert sum(page["cohort_unlinked"] for page in staged) == 0
    assert all(path.is_file() for members in cohorts.values() for path in members)
    no_drain = list(_pages(paths, aged, grace=0, max_entries=2))
    assert sum(page["cohort_unlinked"] for page in no_drain) == 8
    assert all(not page["errors"] for page in no_drain), no_drain
    assert all(tuple(members)[-1].is_file() for members in cohorts.values())
    assert all(path.is_file() for path in cohorts["active"])
    assert unsettled_marker.is_file() and (paths.terminal / "unsettled.json").is_file()

    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        pages = list(_pages(paths, aged, grace=0, max_entries=2))
        assert all(not page["errors"] for page in pages), pages
        assert sum(page["cohort_unlinked"] for page in pages) == 2
        assert tuple(cohorts["ref"])[-1].is_file()
        ref_file.unlink()
        assert release_moved_lock_sidecar(ref_file)
        assert sum(page["cohort_unlinked"] for page in _pages(paths, aged, grace=0, max_entries=2)) == 1
        assert all(path.is_file() for path in cohorts["active"])
        assert tuple(cohorts["legacy-reader"])[-1].is_file()

    retired = {path.relative_to(paths.root).as_posix(): raw for key in ("done", "failed", "ref")
               for path, raw in cohorts[key].items()}
    for relative, raw in retired.items():
        assert not (paths.root / relative).exists()
        assert lookup_sealed_receipt(paths, relative) == raw
    for key in ("done", "failed", "ref"):
        assert recovery._terminal_projection_marker_matches(paths, paths.terminal / f"{key}.json")
        with open_request_progress(paths, key, strict=True) as replay:
            assert replay is not None and replay.read() == tuple(cohorts[key].values())[-1]
        chunk = tuple(cohorts[key])[-1]
        assert _lookup_legacy_sealed_receipt(paths, chunk.relative_to(paths.root).as_posix(),
                                            deadline=None) == cohorts[key][chunk]
    rollback = gateway_paths_from_root(paths.root.parent / "rollback-cohorts")
    copytree(paths.receipt_archive / "segments", rollback.receipt_archive / "segments")
    unpacked = unpack_segments_to_legacy(rollback)
    assert not unpacked["invalid"] and not unpacked["conflicts"]
    assert all((rollback.root / relative).read_bytes() == raw for relative, raw in retired.items())
    record_property("aged_cohort_members_retired", len(retired))


def test_large_cohort_projections_retire_with_1203_stream_size_contract(paths):
    from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
    from agent_py_agent.agent.gateway_parts.owner_retention import (
        _lookup_legacy_sealed_receipt,
        _publish_packed_chunk_replay_slice,
        lookup_sealed_receipt,
    )
    from agent_py_agent.agent.gateway_parts.progress_reader import open_request_progress
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

    def stream_bytes(size):
        head, tail = b'{"event":"delta","text":"', b'"}\n'
        line = head + b'a' * 4096 + tail
        rows, extra = divmod(size - len(head) - len(tail), len(line))
        return line * rows + head + b'z' * extra + tail

    older_file_limit, older_segment_limit = 1_048_576, 8 * 1_048_576
    originals = {}
    assert _sweep(paths, _NOW) == dict(packed=0, unlinked=0)
    for key, successful, stream_size in (
        ("large-done", True, older_file_limit),
        ("large-failed", False, 11 * older_file_limit // 10),
    ):
        _finish(paths, key, new=True, success=successful, sealed_stream=True,
                output="显示正文" * 118_000)
        folder = paths.done if successful else paths.failed
        stream = folder / f"{key}.chunks.jsonl"
        stream.write_bytes(stream_bytes(stream_size))
        projection = folder / f"{key}.json"
        marker = recovery._terminal_projection_marker_path(paths, key)
        assert projection.stat().st_size > 13 * older_file_limit // 10
        originals[key] = {path: path.read_bytes() for path in (projection, marker, stream)}
    assert _hot_files(paths) == []
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    aged = _NOW + 366 * 86400
    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        pages = list(_pages(paths, aged))
        assert all(not page["errors"] for page in pages), pages
        assert sum(page["cohort_unlinked"] for page in pages) == 5
        assert sum(page["cohort_replay_published"] for page in pages) == 1
        assert sum(page["cohort_streams_retained_for_legacy_limit"] for page in pages) == 1
        for page in _pages(paths, aged + _WEEK):
            assert not page["errors"] and not page["cohort_streams_retained_for_legacy_limit"]

        oversized = next(reversed(originals["large-failed"]))
        relative = oversized.relative_to(paths.root).as_posix()
        with pytest.raises(ValueError, match="gateway_legacy_chunk_replay_body_exceeds_1203_limit"):
            _publish_packed_chunk_replay_slice(
                paths, [("large-failed", [(relative, originals["large-failed"][oversized])])],
                now=aged, rebuild_budget=(31, older_segment_limit, time.monotonic() + 5),
            )
    for key, members in originals.items():
        *projections, stream = members
        for path in projections:
            assert not path.exists()
            assert lookup_sealed_receipt(paths, path.relative_to(paths.root).as_posix()) == members[path]
        if key == "large-done":
            assert not stream.exists()
            assert _lookup_legacy_sealed_receipt(paths, stream.relative_to(paths.root).as_posix(),
                                                 deadline=None) == members[stream]
        else:
            assert stream.read_bytes() == members[stream]
            assert _lookup_legacy_sealed_receipt(paths, stream.relative_to(paths.root).as_posix(),
                                                 deadline=None) is None
        with open_request_progress(paths, key, strict=True) as source:
            assert source is not None and source.read() == members[stream]


def test_native_terminal_segment_cohort_retirement_at_366_days(paths):
    from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
    from agent_py_agent.agent.gateway_parts.owner_retention import lookup_sealed_receipt
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

    assert _sweep(paths, _NOW) == dict(packed=0, unlinked=0)
    _finish(paths, "native-closed", new=True, sealed_stream=True)
    assert _hot_files(paths) == []
    stream = paths.done / "native-closed.chunks.jsonl"
    stream.write_bytes(b'{"event":"delta","text":"answer"}\n')
    members = paths.done / "native-closed.json", recovery._terminal_projection_marker_path(paths, "native-closed"), stream
    expected = {path: path.read_bytes() for path in members}
    assert sum(page["cohort_unlinked"] for page in _pages(paths, _NOW + _WEEK - 1)) == 0
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        pages = list(_pages(paths, _NOW + 366 * 86400))
    assert all(not page["errors"] for page in pages), pages
    assert sum(page["cohort_unlinked"] for page in pages) == 3
    assert sum(page["cohort_replay_published"] for page in pages) == 1
    for path, original in expected.items():
        assert not path.exists()
        assert lookup_sealed_receipt(paths, path.relative_to(paths.root).as_posix()) == original


def _process_descriptor_count():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.GetProcessHandleCount.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        count = wintypes.DWORD()
        assert kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(count))
        return count.value
    directory = "/proc/self/fd" if Path("/proc/self/fd").is_dir() else "/dev/fd"
    return len(os.listdir(directory))


@pytest.mark.parametrize("large_channel,small_channel", [("local", "feishu"), ("feishu", "local")])
@pytest.mark.parametrize("expire_large", [False, True], ids=["default-budget", "expired-cursor"])
def test_aged_large_native_cohort_does_not_starve_other_channel(
    tmp_path, monkeypatch, large_channel, small_channel, expire_large, record_property,
):
    from agent_py_agent.agent.common.json_io import write_json_file_atomic as write_owner_json
    from agent_py_agent.agent.gateway_parts.owner_retention import lookup_sealed_receipt
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.cli import gateway_loops
    from agent_py_agent.cli.models import GatewayRunContext

    base = ensure_my_agent_home(tmp_path / "home")
    policy = json.loads(base.owner_retention_json.read_bytes())
    policy.update(maintenance_enabled=True, legal_hold=False)
    write_owner_json(base.owner_retention_json, policy)
    paths = gateway_paths_from_root(base.owner_workspace_dir / "runtime/services/gateway")
    paths.root.mkdir(parents=True, mode=0o700)
    config_path = tmp_path / "agent.yaml"
    config_path.write_bytes((Path(__file__).resolve().parents[1] / "config/agent_config.yaml").read_bytes())
    config = load_config(config_path)
    config.gateway_terminal_loose_grace_seconds = 42.5
    context = GatewayRunContext(agent=SimpleNamespace(config=config, home_paths=base),
                                paths=paths, config_path=config_path)
    controller = gateway_loops._GatewayStorageMigrationController(context)
    assert controller.cpu_budget == 0.25

    assert _sweep(paths, _NOW) == dict(packed=0, unlinked=0)
    originals, projections = {}, {}
    for key, channel, completed_at, size in (
        ("large", large_channel, _NOW, 13_599_000),
        ("small", small_channel, _NOW + 1, 7_600),
    ):
        line = "模型回答：双渠道终态回读。"
        output = line * (size // len(line.encode()))
        values = _values(paths, key, channel=channel, completed_at=completed_at)
        originals.update(_finish(paths, key, new=True, output=output, values=values))
        members = paths.done / f"{key}.json", recovery._terminal_projection_marker_path(paths, key)
        projections[key] = {path: path.read_bytes() for path in members}
    assert 13_500_000 <= len(projections["large"][paths.done / "large.json"]) <= 13_700_000
    assert not _hot_files(paths)
    with segments._segment_index(paths) as db:
        assert db.execute("SELECT name FROM gw_seg_cohort ORDER BY completed_at, name").fetchall() == [
            ("large.json",), ("small.json",),
        ]

    aged = _NOW + 366 * 86400
    dispatch = gateway_loops._compact_legacy_slice
    receipts = []
    retired_at = {}
    expiry_turns = []
    offset = 0.0

    if expire_large:
        retire = segments._retire_terminal_cohort_locked

        def expire_large_until_small_turn(paths, db, name, **kwargs):
            nonlocal offset
            if name == "large.json" and "small" not in retired_at:
                # 大件取得转换锁后才使本片超时，确保该游标必须越过它才能看到小件。
                offset = 0.075
                expiry_turns.append(len(receipts) + 1)
                raise BlockingIOError("切片已到期")
            return retire(paths, db, name, **kwargs)

        monkeypatch.setattr(segments, "_retire_terminal_cohort_locked", expire_large_until_small_turn)
        monkeypatch.setattr(segments, "time", SimpleNamespace(
            time=time.time, time_ns=time.time_ns, monotonic=lambda: time.monotonic() + offset,
        ))

    def observe_dispatch(kind, source, options, *, still_idle):
        nonlocal offset
        offset = 0.0
        assert kind == "gateway_terminal" and source is paths
        assert options["max_ms"] == 75 and options["allow_unlink"]
        assert options["loose_grace_seconds"] == 42.5
        receipt = dispatch(kind, source, {**options, "now": aged}, still_idle=still_idle)
        receipts.append(receipt)
        return receipt

    monkeypatch.setattr(gateway_loops, "_compact_legacy_slice", observe_dispatch)
    fd_before = _process_descriptor_count()
    for turn in range(1, 21):
        assert controller._host_pack_turn()
        assert len(receipts) == turn and receipts[-1] is not None
        assert not receipts[-1]["errors"], receipts[-1]
        for key, members in projections.items():
            if all(not path.exists() for path in members):
                retired_at.setdefault(key, turn)
        if len(retired_at) == len(projections):
            break
        time.sleep(controller._pack_pause)

    fd_after = _process_descriptor_count()
    assert fd_after == fd_before
    record_property("file_descriptors", f"{fd_before}->{fd_after}")
    record_property("cohort_retired_at", retired_at)
    slice_progress = [receipt["cohort_unlinked"] for receipt in receipts]
    assert retired_at.get("small", 21) <= 3, (retired_at, slice_progress)
    assert "large" in retired_at, slice_progress
    if expire_large:
        assert expiry_turns and expiry_turns[-1] < retired_at["small"] < retired_at["large"]
    assert sum(receipt["cohort_unlinked"] for receipt in receipts) == 4
    with segments._segment_index(paths) as db:
        assert db.execute("SELECT COUNT(*) FROM gw_seg_cohort").fetchone() == (0,)
    for members in projections.values():
        for path, raw in members.items():
            assert lookup_sealed_receipt(paths, path.relative_to(paths.root).as_posix()) == raw
    _verify(paths, originals)


@pytest.mark.parametrize("large_channel,small_channel", [("local", "feishu"), ("feishu", "local")])
def test_large_legacy_terminal_does_not_starve_other_channel(tmp_path, monkeypatch, large_channel, small_channel):
    from agent_py_agent.agent.common import json_io

    owner = "local/main" if large_channel == "local" else "providers/feishu/users/w4-user"
    root = tmp_path / "owners" / owner / "workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    paths = gateway_paths_from_root(root)
    line = "模型回答：双渠道终态回读。"
    large_output = line * (13_599_000 // len(line.encode()))
    large = _finish(paths, "large", new=False, output=large_output, values=_values(paths, "large", channel=large_channel))
    small = _finish(paths, "small", new=False, values=_values(paths, "small", channel=small_channel))
    assert 13_500_000 <= len(large["requests/terminal/large.json"]) <= 13_700_000

    directory_page = segments.directory_page

    def large_first(root, parts, cursor, limit):
        names, cursor, complete = directory_page(root, parts, cursor, limit)
        if parts == ("requests", "terminal"):
            names = sorted(names, key=lambda name: name != "large.json")
        return names, cursor, complete

    monkeypatch.setattr(segments, "directory_page", large_first)
    clock = time.monotonic()
    slice_time = SimpleNamespace(**vars(time))
    slice_time.monotonic = lambda: clock
    monkeypatch.setattr(segments, "time", slice_time)
    monkeypatch.setattr(json_io, "time", slice_time)
    frame = segments._frame
    large_attempts = 0

    def finish_large_frame(directory, name, *args):
        nonlocal clock, large_attempts
        result = frame(directory, name, *args)
        if (directory, name) == ("responses", "large.json"):
            # 真实帧生成后越过 75 毫秒准入截止线，首次再模拟一次暂时争用。
            clock += 0.080
            large_attempts += 1
            if large_attempts == 1:
                raise BlockingIOError("大终态发表暂时争用")
        return result

    monkeypatch.setattr(segments, "_frame", finish_large_frame)

    def maintenance(now):
        report = compact_legacy_gateway_terminal_slice(paths, now=now, unlink_grace_seconds=_WEEK)
        assert not report["errors"], report
        return report

    first = maintenance(_NOW)
    assert first["skipped"] and not first["complete"] and large_attempts == 1
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "small.json") is None
    second = maintenance(_NOW)
    assert second["packed"] == 2 and large_attempts == 1
    _verify(paths, small)
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "large.json") is None

    expected = large | small
    packed = first["packed"] + second["packed"]
    for _ in range(4):
        packed += maintenance(_NOW)["packed"]
        if packed == len(expected):
            break
    assert packed == len(expected)
    assert all((root / relative).exists() for relative in expected)

    unlinked = 0
    for _ in range(4):
        report = maintenance(_NOW + _WEEK)
        assert report["packed"] == 0
        unlinked += report["unlinked"]
        if unlinked == len(expected):
            break
    assert unlinked == len(expected)
    assert not _hot_files(paths)
    _verify(paths, expected)


@pytest.mark.parametrize("failure", ("packed_frame", "legacy_frame", "busy_read", "wrapped_busy_read"))
def test_terminal_cohort_replay_isolates_only_bad_request_and_recovers(paths, failure, monkeypatch):
    from agent_py_agent.agent.gateway_parts import owner_retention
    from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

    def inspect(sql, args=()):
        with segments._segment_index(paths) as db:
            return db.execute(sql, args).fetchone()

    def scan_state():
        return json.loads(inspect("SELECT state FROM gw_seg_scan WHERE id=1")[0])

    def sweep_page():
        return compact_legacy_gateway_terminal_slice(paths, now=aged, unlink_grace_seconds=0, max_ms=900)

    def flip_byte(file, offset, length):
        with file.open("r+b") as out:
            out.seek(offset)
            offset += out.read(length).index(b'"body":"') + len(b'"body":"')
            out.seek(offset)
            original = out.read(1)
            out.seek(offset)
            out.write(b"A" if original != b"A" else b"B")
        return file, offset, original

    # 两个请求在同一宿主、同一回放批；坏项排在健康项前。
    bad, good = "a-replay-bad", "b-replay-healthy"
    for key, success in ((bad, False), (good, True)):
        _finish(paths, key, new=False, success=success, sealed_stream=True)
        folder = paths.done if success else paths.failed
        (folder / f"{key}.chunks.jsonl").write_bytes(
            (json.dumps({"event": "delta", "text": key}) + "\n").encode()
        )
    assert _sweep(paths, _NOW, 0) == dict(packed=6, unlinked=6)
    hot = {bad: paths.failed / f"{bad}.chunks.jsonl", good: paths.done / f"{good}.chunks.jsonl"}
    relative = {key: source.relative_to(paths.root).as_posix() for key, source in hot.items()}
    original = {key: source.read_bytes() for key, source in hot.items()}

    aged = _NOW + 366 * 86400
    _, identity = _old_birth(True)
    _write_stop_fact(paths, identity=identity)
    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        healthy_marker = recovery._terminal_projection_marker_path(paths, good)
        if failure == "packed_frame":
            remove = segments._remove_verified

            def delay_healthy_marker(paths, parts, snapshot):
                if paths.root.joinpath(*parts) == healthy_marker:
                    raise BlockingIOError("故障注入：流已入队，健康请求的完成标记仍待清理")
                remove(paths, parts, snapshot)

            with monkeypatch.context() as patch:
                patch.setattr(segments, "_remove_verified", delay_healthy_marker)
                initial = sweep_page()
            assert healthy_marker.exists()
            assert inspect("SELECT stream_only FROM gw_seg_cohort WHERE name=?", (good + ".json",)) == (0,)
        else:
            initial = sweep_page()
        assert not initial["errors"] and initial["cohort_replay_published"] == 0, initial
        assert set(scan_state()["replay_pending"]) == {bad, good}

        fault = None
        with monkeypatch.context() as patch:
            if failure == "packed_frame":
                directory, name = relative[bad].rsplit("/", 1)
                segment, offset, length, *_ = inspect(segments._ROW, (directory, name))
                fault = flip_byte(paths.receipt_archive / "segments" / segment, offset, length)
            elif failure == "legacy_frame":
                owner_retention._publish_packed_chunk_replay_slice(
                    paths, [(bad, [(relative[bad], original[bad])])], now=aged,
                    rebuild_budget=(32, owner_retention._RECEIPT_MAX_SEGMENT_BYTES, None),
                )
                segment, offset, length, _ = owner_retention._sealed_receipt_row(paths, relative[bad])
                fault = flip_byte(paths.root.joinpath(*owner_retention._receipt_segment_parts(segment)), offset, length)
            else:
                read_row = segments._read_row

                def busy_on_one_request(paths, row, relpath, **kwargs):
                    if relpath == relative[bad]:
                        if failure == "wrapped_busy_read":
                            raise ProjectionReadUnavailableError(
                                "故障注入：仅该请求的投影读取超时", reason="projection_read_deadline", retryable=True,
                            )
                        raise BlockingIOError("故障注入：仅该请求的段帧暂时不可读")
                    return read_row(paths, row, relpath, **kwargs)

                patch.setattr(segments, "_read_row", busy_on_one_request)

            partial = sweep_page()
            state = scan_state()
            assert partial["cohort_replay_published"] == 1, partial
            assert not hot[good].exists()
            assert not healthy_marker.exists()
            assert owner_retention._lookup_legacy_sealed_receipt(paths, relative[good], deadline=None) == original[good]
            assert hot[bad].read_bytes() == original[bad]
            assert inspect("SELECT stream_only FROM gw_seg_cohort WHERE name=?", (bad + ".json",)) == (1,)
            if failure in ("busy_read", "wrapped_busy_read"):
                assert partial["errors"] == []
                assert state["replay_pending"] == {bad: {relative[bad]: 2 * len(original[bad]) + 512}}
            else:
                assert state["replay_pending"] == {}
                (error,) = partial["errors"]
                assert error["request_id"] == bad
                assert error["error_code"] == "GATEWAY_COHORT_REPLAY_ISOLATED"
                assert error["stage"] == ("read_packed_stream" if failure == "packed_frame" else "publish_sealed_replay")
                assert error["effect_outcome"] == "hot_stream_retained"

        if fault is not None:
            file, offset, byte = fault
            with file.open("r+b") as out:
                out.seek(offset)
                out.write(byte)
        repaired = list(_pages(paths, aged, grace=0))
        assert all(not page["errors"] for page in repaired), repaired
        if failure != "legacy_frame":
            assert sum(page["cohort_replay_published"] for page in repaired) == 1
        assert not hot[bad].exists()
        assert owner_retention._lookup_legacy_sealed_receipt(paths, relative[bad], deadline=None) == original[bad]
        assert scan_state()["replay_pending"] == {}
        assert inspect("SELECT stream_only FROM gw_seg_cohort WHERE name=?", (bad + ".json",)) is None
