"""通过 Gateway 生产提交、投影和重放读口验证两阶段封段。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing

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

_COUNT = 301
_NOW = 1770000000
_WEEK = 7 * 86400


@pytest.fixture(params=["local/main", "providers/feishu/users/w4-user"])
def paths(tmp_path, request):
    root = tmp_path / "owners" / request.param / "workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    return gateway_paths_from_root(root)


def _values(paths, key):
    channel = "feishu" if "feishu" in paths.root.parts else "local"
    submitted = {"id": key, "kind": "ask", "user_id": "w4-user", "prompt": "终态回读",
                 "metadata": {"channel": channel, "client_input_digest": key}}
    response = {"id": key, "ok": True, "status": "done", "ended_at": _NOW, "output": key}
    receipt = delivery.GatewayInputReceipt(
        request_id=key, client_input_digest=delivery._prepared_request_digest(submitted),
        client_message_id=key, state="consumed", prepared_request=submitted,
        prepared_payload_digest=delivery._prepared_payload_digest(submitted),
        guidance_dedupe_key=key, target_turn_id=key, updated_at=_NOW,
    )
    return submitted, response, receipt


def _finish(paths, key, *, new):
    submitted, response, receipt = _values(paths, key)
    name = key + ".json"
    terminal = recovery._terminal_gateway_request_payload(key, submitted, response)
    canonical = paths.terminal / name
    if new:
        recovery._commit_gateway_terminal_request(paths, paths.processing / name, paths.done, key, terminal)
    else:
        write_json_file_atomic(canonical, terminal)
        write_json_file_atomic(paths.done / name, terminal)
    write_json_file_atomic(paths.responses / name, response)
    result = {p.relative_to(paths.root).as_posix(): p.read_bytes() for p in (canonical, paths.responses / name)}
    recovery.mark_gateway_terminal_projection_complete(paths, key, response, settlement_pending=False)
    receipt_path = delivery.gateway_input_receipt_path(paths, key)
    if new:
        with gateway_turn_transition(paths, key):
            delivery._commit_consumed_input_locked(paths, receipt)
    else:
        write_json_file_atomic(receipt_path, receipt.to_dict())
    from agent_py_agent.agent.common.json_io import serialize_private_json_no_newline
    result[f"input_receipts/{name}"] = serialize_private_json_no_newline(receipt.to_dict()).encode()
    return result


def _pages(paths, now, grace=_WEEK, *, period="day", max_bytes=50 * 1024 * 1024):
    for _ in range(1000):
        report = compact_legacy_gateway_terminal_slice(paths, now=now, max_entries=31, max_ms=400, period=period,
                                                       max_bytes=max_bytes, unlink_grace_seconds=grace)
        assert report["scanned_entries"] <= 31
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
    with closing(sqlite3.connect(paths.receipt_archive / "terminal-segments.sqlite3")) as db:
        assert db.execute("SELECT is_legacy,count(*) FROM files GROUP BY is_legacy").fetchall() == [(0, 3 * _COUNT)]
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
    (paths.receipt_archive / "terminal-segments.sqlite3").unlink()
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
            release.wait(120)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert ready.wait(5)
        assert _sweep(paths, _NOW, grace=0)["unlinked"] == len(expected) - 1
        assert locked.exists()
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
    with closing(sqlite3.connect(paths.receipt_archive / "terminal-segments.sqlite3")) as db:
        segment, offset = db.execute("SELECT segment,offset FROM files WHERE directory=? AND name=?",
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


def test_sealed_http_poll_and_adapter_delivery(paths, tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.auth.manager import AuthManager
    from agent_py_agent.agent.auth.middleware import AuthMiddleware
    from agent_py_agent.agent.gateway_parts import adapter_late
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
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
    adapter = SimpleNamespace(root=paths.root.parent / "adapter")
    adapter_late._record_late_pending(adapter, "wire", 1)
    assert [row["request_id"] for row in adapter_late.check_late_responses(adapter)] == ["wire"]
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
