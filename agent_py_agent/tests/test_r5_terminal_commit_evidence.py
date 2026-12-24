"""同一回合的结算、展示与清退必须各自有可复核的提交依据。"""
from __future__ import annotations

import json
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.gateway_parts import durable_commit, io, owner_retention, recovery
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.cli import prepare_runtime_db_rollback as rollback
from agent_py_agent.tests.test_r5_terminal_projection_recovery import _archive, _submission


@pytest.fixture(params=["local/main", "providers/feishu/users/fixture"], ids=["local", "feishu"])
def paths(tmp_path, request, monkeypatch):
    # 只固定业务时钟；锁等待仍用真实单调预算。
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    paths = gateway_paths_from_root(tmp_path / "owners" / request.param / "workspace/runtime/services/gateway")
    ensure_gateway_folders(paths)
    return paths


@pytest.fixture(params=["local/main", "providers/feishu/users/fixture"], ids=["local", "feishu"])
def legacy_paths(tmp_path, request, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    # 专门覆盖旧松散文件与终态段打包路径的用例，需保持非 kept_files 布局。
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "owners" / request.param / "workspace/runtime/services/gateway")
        ensure_gateway_folders(paths)
        yield paths


def _settle(paths, turn_id, settled):
    """Settle the inputs of a finished turn and note the result on its marker, as the recovery lane does."""
    settled = recovery._settle_terminal_inputs(paths, turn_id, None, settled)
    recovery._record_terminal_settlement(paths, turn_id, settled)
    return settled


def test_retirement_requires_readable_backing_stamp(legacy_paths, monkeypatch):
    paths = legacy_paths
    segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5, loose_grace_seconds=60)
    canonical = _archive(paths, "stamp")
    recovery._project_recovered_terminal_response(paths, canonical.stem, True)
    response = paths.responses / canonical.name
    before = canonical.read_bytes(), response.read_bytes()
    read = segments._read_row

    def unavailable(root, row, relative, **kwargs):
        if relative == "responses/stamp.json" and kwargs.get("stamp_only"):
            raise DataCorruptionError("gateway_terminal_segment_readback_invalid")
        return read(root, row, relative, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(segments, "_read_row", unavailable)
        segments.pack_completed_gateway_terminal(paths, "poll", now=time.time() + 61)
        assert canonical.is_file() and response.is_file()
        assert (canonical.read_bytes(), response.read_bytes()) == before
    segments.pack_completed_gateway_terminal(paths, "stamp", now=time.time() + 62)
    assert not canonical.exists() and not response.exists()
    assert recovery._terminal_projection_marker_matches(paths, canonical)


def _receipt(paths):
    key = "settled"
    request = _submission(paths, key)
    return delivery.GatewayInputReceipt(
        key, delivery._prepared_request_digest(request), key, "consumed", request,
        delivery._prepared_payload_digest(request), key, target_turn_id=key, updated_at=time.time() - 5,
    )


@pytest.mark.parametrize("packing", [False, True])
def test_declined_pack_cannot_retime_a_consumed_receipt(legacy_paths, monkeypatch, packing):
    paths = legacy_paths
    receipt = _receipt(paths)
    if packing:
        segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)
    with io.gateway_turn_transition(paths, receipt.request_id):
        delivery._commit_consumed_input_locked(paths, receipt)
        monkeypatch.setattr(segments, "write_consumed_gateway_input_locked", lambda *_a, **_kw: False)
        delivery._commit_consumed_input_locked(paths, replace(receipt, updated_at=time.time()))
    assert delivery.read_gateway_input_receipt(paths, receipt.request_id) == receipt


@pytest.mark.parametrize("busy_at", ["policy", "receipt"])
def test_busy_index_keeps_original_input_retryable(legacy_paths, monkeypatch, busy_at):
    paths = legacy_paths
    segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)
    receipt = _receipt(paths)
    hot = delivery.gateway_input_receipt_path(paths, receipt.request_id)

    def busy(*args, **kwargs):
        raise BlockingIOError("模拟索引忙")

    with io.gateway_turn_transition(paths, receipt.request_id):
        delivery._commit_consumed_input_locked(paths, receipt)
        assert not hot.exists()
        with monkeypatch.context() as patch:
            method = "gateway_terminal_packing_policy" if busy_at == "policy" else "lookup_gateway_terminal_segment"
            patch.setattr(segments, method, busy)
            with pytest.raises(BlockingIOError):
                delivery._commit_consumed_input_locked(paths, replace(receipt, updated_at=time.time()))
        assert not hot.exists()
        delivery._commit_consumed_input_locked(paths, replace(receipt, updated_at=time.time()))
    assert delivery.read_gateway_input_receipt(paths, receipt.request_id) == receipt


_PARTIAL = [b'{"id":', '{"output":"好'.encode()[:-1]]


@pytest.mark.parametrize("partial", _PARTIAL, ids=["json", "utf8"])
def test_response_projection_replays_incomplete_write_once(paths, caplog, partial):
    canonical = _archive(paths, "reply")
    original = canonical.read_bytes()
    response = paths.responses / canonical.name
    response.write_bytes(partial)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (1, [])
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (0, [])
    assert canonical.read_bytes() == original
    assert io.read_json_file(response) == json.loads(original)["terminal_response"]
    assert recovery._terminal_projection_marker_matches(paths, canonical)
    assert sum("GATEWAY_TERMINAL_PROJECTION_REBUILT artifact=responses " in row.message
               for row in caplog.records) == 1


@pytest.mark.parametrize("partial", _PARTIAL, ids=["json", "utf8"])
def test_unreadable_confirmation_cannot_be_cleared_by_display(paths, partial):
    canonical = _archive(paths, "confirmation")
    marker = durable_commit.terminal_confirmation_path(canonical)
    response = io.read_json_file(canonical)["terminal_response"]
    io.write_json_file_atomic(paths.responses / canonical.name, response)
    marker.write_bytes(partial)
    _settle(paths, canonical.stem, True)  # an unreadable confirmation is left for the canonical recovery
    recovery.mark_gateway_terminal_projection_complete(paths, canonical.stem, response)
    assert io.read_json_file(marker)["settlement_pending"] is True
    assert not recovery._terminal_projection_marker_matches(paths, canonical)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (1, [])
    assert recovery._terminal_projection_marker_matches(paths, canonical)


def test_confirmation_merges_settlement_published_during_sync(paths, monkeypatch):
    canonical = _archive(paths, "confirm")
    payload = io.read_json_file(canonical)
    marker = durable_commit.terminal_confirmation_path(canonical)
    snapshot = recovery.read_json_snapshot
    pending = []

    def first_read(path, **kwargs):
        if path == marker and not pending:
            return io.GatewayJsonReadReport({})
        return snapshot(path, **kwargs)

    def sync(*_args):
        pending.append(_settle(paths, canonical.stem, False))

    monkeypatch.setattr(recovery, "read_json_snapshot", first_read)
    monkeypatch.setattr(durable_commit, "reaffirm_durable_commit", sync)
    with io.gateway_turn_transition(paths, canonical.stem):
        recovery._confirm_terminal_durability(canonical, payload)
    assert pending == [False]
    current = io.read_json_file(marker)
    assert current[durable_commit.TERMINAL_COMMIT_TOKEN] == payload[durable_commit.TERMINAL_COMMIT_TOKEN]
    assert current["settlement_pending"] is True


@pytest.mark.parametrize("side", ["done", "failed"])
def test_repair_waits_for_strict_snapshot_before_changing_a_display(legacy_paths, monkeypatch, side):
    paths = legacy_paths
    canonical = _archive(paths, "repair")
    payload = io.read_json_file(canonical)
    target = getattr(paths, side) / canonical.name
    target.write_bytes(_PARTIAL[0])
    read = io.nofollow_fs.read_bytes_snapshot_beneath

    def refused(root, parts, **kwargs):
        if root == paths.root and parts == ("requests", side, canonical.name) and kwargs.get("require_dir_fd"):
            raise io.nofollow_fs.NoFollowPathError("模拟严格快照暂不可用")
        return read(root, parts, **kwargs)

    with io.gateway_turn_transition(paths, canonical.stem):
        with monkeypatch.context() as patch:
            patch.setattr(io.nofollow_fs, "read_bytes_snapshot_beneath", refused)
            with pytest.raises(io.nofollow_fs.NoFollowPathError):
                recovery._commit_gateway_terminal_request(paths, canonical, paths.done, canonical.stem, payload)
            assert target.read_bytes() == _PARTIAL[0]
        recovery._commit_gateway_terminal_request(paths, canonical, paths.done, canonical.stem, payload)
    assert io.read_json_file(paths.done / canonical.name) == payload
    assert not (paths.failed / canonical.name).exists()


@pytest.mark.parametrize("reader", ["maintenance", "rollback"])
def test_readers_wait_for_first_index_schema_without_initializing_it(legacy_paths, reader):
    paths = legacy_paths
    paths.receipt_archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    index = paths.receipt_archive / "terminal-segments.sqlite3"
    assert ensure_private_sqlite_birth(index)
    if reader == "maintenance":
        assert owner_retention._read_packed_maintenance_receipt(paths, "requests/terminal/start.json", None) is None
    else:
        assert rollback._gateway_terminal_count(paths) == (0, False)
    assert index.stat().st_size == 0
    segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)
    canonical = _archive(paths, "start")
    recovery._project_recovered_terminal_response(paths, canonical.stem, True)
    assert rollback._gateway_terminal_count(paths) == (2, True)
    raw = owner_retention._read_packed_maintenance_receipt(paths, "requests/terminal/start.json", None)
    assert json.loads(raw)["id"] == "start"
