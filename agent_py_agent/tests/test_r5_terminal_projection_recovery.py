"""验证终态冷段、确认与派生回执在普通中断后可继续提交，不从派生记录推断结果。"""
from __future__ import annotations

import json
import os
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import io, recovery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.durable_commit import (
    TERMINAL_COMMIT_TOKEN,
    terminal_confirmation_path,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import archive_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.response_renderer import (
    read_gateway_terminal_envelope_report,
)
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.scheduler.schedule import build_schedule
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import drop_kept, kept_bytes, kept_exists, put_kept


@pytest.fixture(params=["local/main", "providers/feishu/users/fixture"], ids=["local", "feishu"])
def paths(tmp_path, request):
    root = tmp_path / "owners" / request.param / "workspace/runtime/services/gateway"
    paths = gateway_paths_from_root(root)
    ensure_gateway_folders(paths)
    return paths


def _submission(paths, key):
    provider = "feishu" if "feishu" in paths.root.parts else "local"
    return {"id": key, "kind": "ask", "prompt": "测试", "user_id": "fixture" if provider == "feishu" else "main",
            "metadata": {"channel": provider, "client_input_digest": key}}


def _archive(paths, key, *, ok=True):
    path = paths.processing / f"{key}.json"
    io.write_json_file_atomic(path, _submission(paths, key))
    response = {"id": key, "ok": ok, "status": "done" if ok else "failed", "ended_at": time.time()}
    result = archive_request(paths, path, paths.done if ok else paths.failed, key, terminal_response=response)
    assert result.terminal_committed, result
    assert not path.exists()
    report = read_gateway_terminal_envelope_report(result.terminal_path, include_sealed=True)
    assert not report.load_error and not report.durability_pending
    assert report.payload["terminal_response"] == response
    return result.terminal_path


def _sweep(paths, now=None):
    report = segments.compact_legacy_gateway_terminal_slice(paths, max_ms=5000, unlink_grace_seconds=0, now=now)
    assert not report["errors"], report
    assert report["complete"]
    return report


def test_index_birth_before_first_schema_transaction_does_not_bar_commit(paths):
    paths.receipt_archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    index = paths.receipt_archive / "terminal-segments.sqlite3"
    assert ensure_private_sqlite_birth(index)
    assert segments.gateway_terminal_packing_policy(paths) is None
    key = "during-index-birth"
    canonical = _archive(paths, key)
    assert not index.exists() or index.stat().st_size == 0  # 读者不得替写者初始化。
    segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)
    recovery._project_recovered_terminal_response(paths, key, True)
    assert read_gateway_terminal_envelope_report(canonical, include_sealed=True).payload["status"] == "done"


@pytest.mark.parametrize("interrupted", ["after-index", "prior-fallback"])
def test_consumed_input_survives_interruption_between_index_and_frame_confirmation(paths, monkeypatch, interrupted):
    from agent_py_agent.agent.common.json_io import serialize_private_json_no_newline

    (paths.root / "input_receipts").mkdir(parents=True, exist_ok=True)
    key = "consumed"
    original = _submission(paths, key)
    receipt = delivery.GatewayInputReceipt(
        key, delivery._prepared_request_digest(original), key, "consumed", original,
        delivery._prepared_payload_digest(original), key, target_turn_id=key, updated_at=time.time(),
    )
    hot = delivery.gateway_input_receipt_path(paths, key)
    hot.write_bytes(serialize_private_json_no_newline(replace(receipt, state="active_pending").to_dict()).encode("utf-8"))

    def interrupt(*_args):
        raise OSError("模拟索引已提交、离线确认位尚未写入")

    with io.gateway_turn_transition(paths, key), monkeypatch.context() as patch:
        if interrupted == "after-index":
            patch.setattr(segments, "_confirm_frame", interrupt)
            with pytest.raises(OSError, match="模拟索引已提交"):
                segments.write_consumed_gateway_input_locked(
                    paths, receipt, period="day", max_bytes=segments._DEFAULT_BYTES,
                )
            delivery._commit_consumed_input_locked(paths, receipt)
        else:
            assert segments.write_consumed_gateway_input_locked(
                paths, receipt, period="day", max_bytes=segments._DEFAULT_BYTES,
            )
    if interrupted == "prior-fallback":
        hot.write_bytes(serialize_private_json_no_newline(
            {**receipt.to_dict(), "terminal_segment_generation": receipt.prepared_payload_digest}
        ).encode("utf-8"))
    assert hot.is_file() or kept_exists(hot)
    published = segments.lookup_gateway_terminal_segment(paths, "input_receipts", hot.name)
    assert json.loads(published) == receipt.to_dict()
    if interrupted == "after-index":
        assert kept_bytes(hot) == published
    else:
        # 老进程留在原处的那份先接进库；满七天归档时认得出归档里已有同一次结算，只删库里这一行。
        assert _sweep(paths)["unlinked"] == 0 and kept_exists(hot) and not os.path.lexists(hot)
        later = time.time() + 8 * 86400
        _sweep(paths, now=later)  # 没有终态的回执一天只找一遍，轮到它的是再下一轮
        assert _sweep(paths, now=later + 7200)["unlinked"] == 1
        assert not kept_exists(hot) and _sweep(paths, now=later + 14400)["unlinked"] == 0
    assert segments.lookup_gateway_terminal_segment(paths, "input_receipts", hot.name) == published
    assert delivery.read_gateway_input_receipt(paths, key) == receipt


@pytest.mark.parametrize(("artifact", "partial"), [
    ("confirmation", b'{"request_id":'),
    ("done", b'{"terminal_response":'),
    ("failed", '{"status_message":"未'.encode()[:-1]),
])
def test_incomplete_derived_record_does_not_cancel_canonical_commit_or_skip_inputs(
    paths, monkeypatch, caplog, artifact, partial,
):
    key = "interrupted"
    canonical = paths.terminal / f"{key}.json"
    marker = terminal_confirmation_path(canonical)
    target = marker if artifact == "confirmation" else getattr(paths, artifact) / canonical.name
    put_kept(target, partial)
    settlements = []
    settle = delivery.settle_gateway_inputs_for_turn

    def observe(*args, **options):
        settlements.append(options["target_turn_id"])
        return settle(*args, **options)

    monkeypatch.setattr(delivery, "settle_gateway_inputs_for_turn", observe)
    assert _archive(paths, key, ok=artifact != "failed") == canonical
    assert settlements == [key]
    source = kept_bytes(canonical)
    assert io.read_json_file(marker)[TERMINAL_COMMIT_TOKEN] == json.loads(source)[TERMINAL_COMMIT_TOKEN]
    if artifact != "confirmation":
        assert io.read_json_file(target) == json.loads(source)
    recovery._project_recovered_terminal_response(paths, key, True)
    assert io.read_json_file(marker)["settlement_pending"] is False
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (0, [])
    assert kept_bytes(canonical) == source
    warnings = [rec.message for rec in caplog.records if "GATEWAY_TERMINAL_PROJECTION_REBUILT" in rec.message]
    assert len(warnings) == 1 and f"artifact={artifact}" in warnings[0]


def test_stale_stamp_read_cannot_abort_other_terminal_repairs(paths, monkeypatch, caplog):
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    first = _archive(paths, "a")
    recovery._project_recovered_terminal_response(paths, first.stem, True)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (0, [])
    second = _archive(paths, "b")
    # 模拟 responses 已不在 kept_files 中而需回退查封存时间戳，且该行派生时间戳不可读。
    kept_files.note_archive(paths.root)
    drop_kept(paths.responses / first.name)
    lookup = segments.lookup_gateway_terminal_segment

    def interrupted(owner, directory, name, **options):
        if directory == "responses" and name == first.name and options.get("stamp_only"):
            raise DataCorruptionError("gateway_terminal_segment_readback_invalid")
        return lookup(owner, directory, name, **options)

    current_marker = recovery._terminal_projection_current_marker

    def check_archived_response(owner, canonical, *, marker_report=None):
        if canonical == first and not kept_exists(paths.responses / first.name):
            recovery._terminal_projection_file_stamp(paths.responses / first.name)
        return current_marker(owner, canonical, marker_report=marker_report)

    with monkeypatch.context() as patch:
        patch.setattr(segments, "lookup_gateway_terminal_segment", interrupted)
        patch.setattr(recovery, "_terminal_projection_current_marker", check_archived_response)
        for _ in range(3):
            _, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True)
            assert not errors
        assert kept_exists(first) and not kept_exists(paths.responses / first.name)
        assert recovery._terminal_projection_marker_matches(paths, second)
        assert [key for key, _ in RecoveryPendingIndex(paths.root).page("terminal")] == [first.stem]
        assert not any("GATEWAY_TERMINAL_PROJECTION_REBUILT" in rec.message for rec in caplog.records)
    _, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True)
    assert not errors
    assert recovery._terminal_projection_marker_matches(paths, first)
    assert io.read_json_file(paths.responses / first.name) == io.read_json_file(first)["terminal_response"]
    assert not RecoveryPendingIndex(paths.root).page("terminal")


def _settle(paths, turn_id, settled):
    """Settle the inputs of a finished turn and note the result on its marker, as the recovery lane does."""
    settled = recovery._settle_terminal_inputs(paths, turn_id, None, settled)
    recovery._record_terminal_settlement(paths, turn_id, settled)
    return settled


def test_display_writer_preserves_settlement_debt_recorded_while_it_checked_stamps(paths, monkeypatch):
    canonical = _archive(paths, "display")
    payload = io.read_json_file(canonical)
    response = payload["terminal_response"]
    io.write_json_file_atomic(paths.responses / canonical.name, response)
    update = recovery._update_terminal_marker
    entered = []
    writes = []

    def after_snapshot(marker, merge, *, deadline=None):
        if marker == terminal_confirmation_path(canonical) and not entered:
            entered.append(True)
            writes.append(_settle(paths, canonical.stem, False))
        return update(marker, merge, deadline=deadline)

    monkeypatch.setattr(recovery, "_update_terminal_marker", after_snapshot)
    marker = recovery.mark_gateway_terminal_projection_complete(paths, canonical.stem, response)
    assert writes == [False]
    assert io.read_json_file(marker)["settlement_pending"] is True
    assert not recovery._terminal_projection_marker_matches(paths, canonical)
    assert io.read_json_file(marker)[TERMINAL_COMMIT_TOKEN] == payload[TERMINAL_COMMIT_TOKEN]


def test_empty_index_proves_absence_only_after_a_refill_from_the_segments(paths):
    (paths.receipt_archive / "segments").mkdir(parents=True)
    index = paths.receipt_archive / "terminal-segments.sqlite3"
    assert ensure_private_sqlite_birth(index) and index.stat().st_size == 0
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "old.json") is None
    gw_db = kept_files.db_path_for_root(paths.root, "gateway")
    assert gw_db.stat().st_size > 0


def test_scheduler_commit_and_next_dispatch_do_not_consult_incomplete_gateway_terminal(paths):
    owner = paths.root.parents[3]
    local = "feishu" not in paths.root.parts
    repo = SchedulerRepository(owner / "data/scheduler", owner_provider="local" if local else "feishu",
                               owner_kind="main" if local else "user", owner_id="local/main" if local else "fixture")
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="结算", thread_id="thread-1", source_request_id="schedule-1", prompt="合成任务",
        schedule=build_schedule(kind="every", every_seconds=60, default_timezone="UTC", now=1000),
        now=1000, misfire_grace_seconds=600,
    ))
    [run] = repo.reserve_due_runs(now=1061)
    key = run["run_id"]
    claim = repo.claim_run(key, lease_seconds=300, now=1062)
    repo.mark_run_running(key, claim["claim_id"], now=1063)
    broken = paths.terminal / f"{key}.json"
    partial = b'{"terminal_response":'
    put_kept(broken, partial)
    terminal = repo.finish_run(key, claim["claim_id"], SchedulerRunFinish(status="done", now=1064))
    assert terminal["status"] == "done" and repo.get_active_run(key) is None
    assert repo.effect_run(key)["status"] == "done"
    [successor] = repo.reserve_due_runs(now=1121)
    assert successor["job_id"] == job["job_id"] and successor["run_id"] != key
    assert repo.claim_run(successor["run_id"], lease_seconds=300, now=1122)
    healthy = _archive(paths, "healthy")
    _, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True)
    assert len(errors) == 1 and errors[0].get("quarantined")
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (0, [])
    assert kept_bytes(broken) == partial and not kept_exists(paths.responses / broken.name)
    assert recovery._terminal_projection_marker_matches(paths, healthy)
