"""原处理代次恢复与终态投影预算的行为回归。"""

import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from uuid import uuid4

import pytest

from agent_py_agent.agent.gateway_parts import io, recovery
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_continuation import (
    _record_model_wait,
    read_model_wait_closeout,
)
from agent_py_agent.agent.gateway_parts.request_ready_schema import ready_index_database
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import (
    _old_birth,
    _turn_lock,
    _write_stop_fact,
)


@pytest.fixture
def paths(tmp_path):
    result = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(result)
    return result


def _claim(paths):
    _, queued, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="原任务", save=False))
    claimed = claim_request(paths, queued)
    assert claimed is not None
    return claimed


def _earlier_wait(paths, identity, epoch_delta=1, *, earlier_identity=None):
    claim = _claim(paths)
    io.update_json_file_atomic(claim.path, lambda row: dict(row, lease_process_identity=earlier_identity or identity))
    assert _record_model_wait(claim, "original-model-call", "prepared") == "recorded"
    payload = io.read_json_snapshot(claim.path).payload
    assert read_model_wait_closeout(payload) is not None
    attempt = f"gateway-attempt-{uuid4().hex}"
    payload.update(
        execution_attempt_id=attempt, lease_owner=attempt, lease_epoch=claim.lease_epoch + epoch_delta,
        lease_process={"worker": "C", "generation": "", "mode": "bridge"},
        lease_process_identity=identity, lease_heartbeat_at=1,
    )
    assert read_model_wait_closeout(payload) is None
    io.write_json_file_atomic(claim.path, payload)
    return claim, payload


def _legacy_wait(paths, identity, current_epoch, original_epoch):
    claim = _claim(paths)
    payload = io.read_json_snapshot(claim.path).payload
    # 按旧写入器的七个字段构造，保留真实归档样本中的代次形状。
    payload["model_wait_closeout"] = {
        "schema_version": "gateway_model_wait_closeout.v1",
        "request_id": claim.request_id,
        "execution_attempt_id": claim.execution_attempt_id,
        "lease_epoch": original_epoch,
        "lease_owner": claim.lease_owner,
        "model_call_id": "original-model-call",
        "phase": "prepared",
    }
    attempt = f"gateway-attempt-{uuid4().hex}"
    payload.update(
        execution_attempt_id=attempt, lease_owner=attempt, lease_epoch=current_epoch,
        lease_process={"worker": "C", "generation": "", "mode": "bridge"},
        lease_process_identity=identity, lease_heartbeat_at=1,
    )
    io.write_json_file_atomic(claim.path, payload)
    return claim, payload


def _recover_page(paths, scan, *, startup=True, limit=128):
    params = recovery._RecoveryContext(time.time(), 2, 5, startup, None, None, planned_restart=startup)
    return recovery.recover_gateway_processing_slice(paths, scan, params, limit=limit, slice_ms=1000)


def _active_names(paths):
    from agent_py_agent.agent.user_space import kept_files

    if kept_files.is_enabled(paths.root, scope="gateway"):
        return set(kept_files.listing(paths.processing, "*.json"))
    with closing(sqlite3.connect(ready_index_database(paths.inbox))) as database:
        return {row[0] for row in database.execute("SELECT name FROM active_members")}


@pytest.mark.parametrize("legacy", (False, True), ids=("modern", "historic"))
def test_seven_dead_original_waits_finish_in_bounded_pages(paths, legacy, monkeypatch):
    _, dead = _old_birth(True)
    epochs = ((44, 40), (14, 10), (6, 1), (6, 1), (6, 1), (8, 2), (4, 2))
    waits = [
        _legacy_wait(paths, dead, current, original) if legacy else _earlier_wait(paths, dead, current - original)
        for current, original in epochs
    ]
    assert _active_names(paths) == {claim.path.name for claim, _ in waits}
    # 本例只核七种原领取身份及页上限，实际短片时钟另有专项回归。
    tick = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: tick)
    scan = recovery.ProcessingRecoveryScan()
    recovered = 0
    try:
        for page in range(64):
            result = _recover_page(paths, scan, startup=page == 0, limit=2)
            assert result.summary["checked"] <= 2 and result.summary["requeued"] == 0
            assert result.load_errors == []
            recovered += result.summary["failed"]
            if not scan.more:
                break
    finally:
        scan.close()
    assert recovered == 7 and not _active_names(paths) and not list(paths.inbox.glob("*.json"))
    for claim, source in waits:
        assert not claim.path.exists()
        canonical = io.read_json_snapshot(paths.terminal / claim.path.name).payload
        assert canonical["model_wait_closeout"] == source["model_wait_closeout"]
        assert canonical["request_fingerprint"] == source["request_fingerprint"]
        assert canonical["lease_process_identity"] == source["lease_process_identity"]
        assert (canonical["execution_attempt_id"], canonical["lease_epoch"]) == (
            source["execution_attempt_id"], source["lease_epoch"],
        )
        assert canonical["turn_phase"] == "closed"
        assert canonical["status"] == "failed"
        response = canonical["terminal_response"]
        assert response["error_code"] == "ACTIVE_TURN_OUTCOME_UNCERTAIN"
        assert response["side_effect_state"] == "unknown"
        if legacy:
            assert response["interruption_reason"] == "earlier_model_wait_process_unconfirmed"
            assert "无法确认较早模型调用的结果" in response["user_error"]
        else:
            assert response["interruption_reason"] == "previous_gateway_exit"


def test_startup_retries_share_single_entry_pages_and_survive_the_phase_handoff(paths):
    _, dead = _old_birth(True)
    claims = {claim.path.name: claim for claim in (_claim(paths), _claim(paths))}
    for claim in claims.values():
        io.update_json_file_atomic(claim.path, lambda row: dict(row, lease_process_identity=dead))
    # 使用与恢复流相同的真实目录顺序，避免假定文件系统按名称或写入顺序枚举。
    scan = recovery.ProcessingRecoveryScan()
    blocked, ready = [claims[path.name] for path in paths.processing.iterdir() if path.name in claims]
    try:
        with ThreadPoolExecutor(1) as pool, io.gateway_turn_transition(paths, blocked.request_id):
            for _ in range(8):
                first = pool.submit(_recover_page, paths, scan, limit=1).result(timeout=5)
                if first.summary["checked"]:
                    break
            assert first.summary["requeued"] == 0 and first.summary["checked"] == 1 and scan.more
            results = [
                pool.submit(_recover_page, paths, scan, limit=1, startup=False).result(timeout=5)
                for _ in range(10)
            ]
            assert all(result.summary["checked"] <= 1 and not result.load_errors for result in results)
            assert sum(result.summary["requeued"] for result in results) == 1
            assert blocked.path.exists() and not ready.path.exists() and scan.more
        resumed = 0
        for _ in range(8):
            result = _recover_page(paths, scan, startup=False, limit=1)
            resumed += result.summary["requeued"]
            if not scan.more:
                break
        assert resumed == 1 and not scan.more
    finally:
        scan.close()
    for claim in claims.values():
        queued = io.read_json_snapshot(paths.inbox / claim.path.name).payload
        assert queued["active_turn_recovery"]["cause"] == recovery.GATEWAY_SAFE_RESTART_CAUSE
        assert queued["active_turn_recovery"]["unplanned_resume_count"] == 0


def test_busy_turn_preserves_startup_recovery_context_for_next_page(paths):
    claim = _claim(paths)
    _, dead = _old_birth(True)
    io.update_json_file_atomic(claim.path, lambda row: dict(row, lease_process_identity=dead))
    scan = recovery.ProcessingRecoveryScan()
    try:
        with ThreadPoolExecutor(1) as pool, io.gateway_turn_transition(paths, claim.request_id):
            first = pool.submit(_recover_page, paths, scan).result(timeout=5)
        assert first.summary["requeued"] == 0 and scan.more
        assert claim.path.is_file() and not first.load_errors
        second = _recover_page(paths, scan)
    finally:
        scan.close()
    assert second.summary["requeued"] == 1 and second.summary["failed"] == 0
    queued = io.read_json_snapshot(paths.inbox / claim.path.name).payload
    assert queued["active_turn_recovery"]["cause"] == recovery.GATEWAY_SAFE_RESTART_CAUSE
    assert queued["active_turn_recovery"]["unplanned_resume_count"] == 0


@pytest.mark.parametrize("fault", ["missing_attempt", "foreign_request", "foreign_owner", "future_epoch",
                                  "old_stop", "bad_marker", "live_process", "foreign_process", "unknown_birth",
                                  "missing_earlier_birth", "missing_earlier_fingerprint", "live_earlier_process"])
def test_earlier_wait_proof_preserves_unconfirmed_original(paths, fault):
    _, dead = _old_birth(True)
    earlier_identity = build_process_identity() if fault == "live_earlier_process" else None
    claim, original = _earlier_wait(paths, dead, earlier_identity=earlier_identity)
    marker = original["model_wait_closeout"]
    if fault == "missing_attempt":
        original.pop("execution_attempt_id")
    elif fault == "foreign_request":
        marker["request_id"] = "another-request"
    elif fault == "foreign_owner":
        marker["lease_owner"] = "another-owner"
    elif fault == "future_epoch":
        marker["lease_epoch"] = original["lease_epoch"] + 1
    elif fault == "old_stop":
        marker.update(phase="stop", reason="request_cancelled")
    elif fault == "bad_marker":
        marker["model_call_id"] = 42
    elif fault == "live_process":
        original["lease_process_identity"] = build_process_identity()
    elif fault == "foreign_process":
        original["lease_process_identity"] = dict(dead, host_id="different-host")
    elif fault == "unknown_birth":
        original["lease_process_identity"] = dict(dead, start_time=None)
    elif fault == "missing_earlier_birth":
        marker.pop("lease_process_identity")
    elif fault == "missing_earlier_fingerprint":
        marker.pop("request_fingerprint")
    io.write_json_file_atomic(claim.path, original)
    before = claim.path.read_bytes()
    result = recovery.recover_gateway_processing_requests_report(paths, startup=True)
    assert result.summary["requeued"] == result.summary["failed"] == 0
    assert claim.path.read_bytes() == before and not (paths.terminal / claim.path.name).exists()
    if fault != "live_process":
        [error] = result.load_errors
        assert error["error_code"] == "GATEWAY_MODEL_WAIT_RECOVERY_UNCONFIRMED"
        assert error["effect_outcome"] == "unknown"


@pytest.mark.parametrize("fault", ("extra_field", "malformed_attempt", "missing_fingerprint", "different_request",
                                    "partial_fields", "explicit_missing", "live", "cancel", "stop_fence"))
def test_legacy_wait_preserves_requests_without_exact_recovery_proof(paths, fault):
    _, dead = _old_birth(True)
    claim, original = _legacy_wait(paths, dead, 44, 40)
    marker = original["model_wait_closeout"]
    if fault == "extra_field":
        marker["reason"] = None
    elif fault == "malformed_attempt":
        original.update(execution_attempt_id="unproven", lease_owner="unproven")
    elif fault == "missing_fingerprint":
        original.pop("request_fingerprint")
    elif fault == "different_request":
        marker["request_id"] = "other-request"
    elif fault == "partial_fields":
        marker["request_fingerprint"] = original["request_fingerprint"]
    elif fault == "explicit_missing":
        marker.update(lease_process_identity=None, request_fingerprint=None)
    elif fault == "live":
        original["lease_process_identity"] = build_process_identity()
    elif fault == "cancel":
        original.update(cancel_requested=True, turn_phase="closing")
    elif fault == "stop_fence":
        original["tool_stop_fence"] = "original-stop"
    io.write_json_file_atomic(claim.path, original)
    before = claim.path.read_bytes()
    result = recovery.recover_gateway_processing_requests_report(paths, startup=True)
    assert result.summary["failed"] == result.summary["requeued"] == 0
    assert claim.path.read_bytes() == before and not (paths.terminal / claim.path.name).exists()
    if fault != "live":
        [error] = result.load_errors
        assert error["error_code"] == "GATEWAY_MODEL_WAIT_RECOVERY_UNCONFIRMED"


def test_current_model_wait_writer_distinguishes_missing_evidence_from_historic_format(paths):
    claim = _claim(paths)
    io.update_json_file_atomic(claim.path, lambda row: {k: v for k, v in row.items() if k != "lease_process_identity"})
    assert _record_model_wait(claim, "original-model-call", "prepared") == "recorded"
    payload = io.read_json_snapshot(claim.path).payload
    marker = payload["model_wait_closeout"]
    assert marker["lease_process_identity"] is None and marker["request_fingerprint"] == payload["request_fingerprint"]
    _, dead = _old_birth(True)
    io.write_json_file_atomic(claim.path, dict(payload, lease_process_identity=dead))
    result = recovery.recover_gateway_processing_requests_report(paths, startup=True)
    assert result.summary["failed"] == result.summary["requeued"] == 0
    assert result.load_errors[0]["reason"] == "model_wait_process_birth_identity_missing"
    assert claim.path.exists() and not (paths.terminal / claim.path.name).exists()


@pytest.mark.parametrize("legacy", (False, True), ids=("modern", "historic"))
@pytest.mark.parametrize("winner", ["cancel", "reclaim", "model_wait", "terminal"])
def test_dead_wait_recovery_cas_rechecks_actual_request_under_turn_lock(paths, monkeypatch, winner, legacy):
    _, dead = _old_birth(True)
    claim, original = _legacy_wait(paths, dead, 44, 40) if legacy else _earlier_wait(paths, dead)
    discovered, resume = Event(), Event()
    terminalize = recovery.terminalize_gateway_request_file

    def pause_recovery(*args, **kwargs):
        discovered.set()
        assert resume.wait(5)
        return terminalize(*args, **kwargs)

    monkeypatch.setattr(recovery, "terminalize_gateway_request_file", pause_recovery)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(recovery.recover_gateway_processing_requests_report, paths, startup=True)
        try:
            assert discovered.wait(5)
            if winner == "terminal":
                terminalize(paths, claim.path, paths.done, claim.request_id,
                            terminal_response={"id": claim.request_id, "status": "done", "ok": True})
                authority = paths.terminal / claim.path.name
            else:
                with io.gateway_turn_transition(paths, claim.request_id):
                    if winner == "cancel":
                        original.update(cancel_requested=True, turn_phase="closing")
                    elif winner == "reclaim":
                        attempt = f"gateway-attempt-{uuid4().hex}"
                        original.update(execution_attempt_id=attempt, lease_owner=attempt,
                                        lease_epoch=original["lease_epoch"] + 1)
                    else:
                        original["model_wait_closeout"]["model_call_id"] = "other-original-call"
                    io.write_json_file_atomic(claim.path, original)
                authority = claim.path
            before = authority.read_bytes()
        finally:
            resume.set()
        result = future.result(timeout=5)
    assert result.summary["failed"] == result.summary["requeued"] == 0
    assert authority.read_bytes() == before and not list(paths.inbox.glob("*.json"))


@pytest.mark.parametrize("status", ["work_pending", "done"])
def test_work_pending_and_historic_terminal_restore_the_done_projection(paths, status):
    claim = _claim(paths)
    response = {"id": claim.request_id, "status": status, "ok": status == "done", "turn_phase": "closed",
                "error_code": "", "error": "", "foreground_work": {"work_pending": True}}
    canonical = recovery.terminalize_gateway_request_file(
        paths, claim.path, paths.done, claim.request_id, terminal_response=response,
    )
    original = canonical.read_bytes()
    projection = paths.done / canonical.name
    projection.unlink()
    loose_chunk = gateway_chunk_path(paths, claim.request_id)
    loose_chunk.write_text('{"event":"test"}\n')
    result, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, deadline=time.monotonic() + 1)
    assert result == 1 and not errors
    assert canonical.read_bytes() == original
    assert projection.exists() and (paths.done / loose_chunk.name).is_file()
    assert not (paths.failed / canonical.name).exists() and not loose_chunk.exists()
    public = io.read_json_snapshot(io.gateway_response_path(paths, claim.request_id)).payload
    assert public["status"] == status and public["ok"] is (status == "done")


@pytest.mark.skipif(os.name == "nt", reason="原回合文件锁清退需要 POSIX 目录 FD")
def test_closed_work_pending_terminal_can_retire_drained_turn_sidecar(paths):
    from agent_py_agent.agent.user_space import kept_files

    # 验证旧回合 .transition.lock 侧车清退；kept_files 模式下不新建磁盘侧车锁。
    with kept_files.writable_process_scope(False):
        kept_files.export_all(paths.root, scope="gateway")
        ensure_gateway_folders(paths)
        claim = _claim(paths)
        response = {"id": claim.request_id, "status": "work_pending", "ok": False}
        canonical = recovery.terminalize_gateway_request_file(
            paths, claim.path, paths.done, claim.request_id, terminal_response=response,
        )
        original = canonical.read_bytes()
        _, dead = _old_birth(True)
        _write_stop_fact(paths, identity=dead)
        sidecar = _turn_lock(paths, claim.request_id)
        with standalone_lifecycle_guard(paths.root) as held, io.gateway_lock_retirement_scope(paths, held) as drained:
            assert drained and sidecar.exists()
            with io.gateway_turn_transition(paths, claim.request_id):
                assert io.retire_gateway_turn_transition(paths, claim.request_id)
        assert not sidecar.exists() and canonical.read_bytes() == original


def test_terminal_ack_waits_but_visit_advances_after_expired_marker_read(paths, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    # 验证旧松散布局下 RecoveryPendingIndex.refresh(force=True) 与 terminal_cursor 推进。
    with kept_files.writable_process_scope(False):
        kept_files.export_all(paths.root, scope="gateway")
        ensure_gateway_folders(paths)
        claim = _claim(paths)
        response = {"id": claim.request_id, "status": "done", "ok": True}
        canonical = recovery.terminalize_gateway_request_file(
            paths, claim.path, paths.done, claim.request_id, terminal_response=response,
        )
        recovery._project_recovered_terminal_response(paths, claim.request_id, True)
        index = RecoveryPendingIndex(paths.root)
        index.refresh("terminal", paths.terminal, force=True)
        [key] = index.page("terminal")
        assert key[0] == claim.request_id
        settled = recovery._terminal_projection_settled
        deadline = time.monotonic() + 1

        cursor = paths.root / "projection_state" / "terminal_cursor.json"
        page = {}
        with monkeypatch.context() as patch:
            def expire_after_read(*args, **kwargs):
                result = settled(*args, **kwargs)
                assert result
                patch.setattr(recovery.time, "monotonic", lambda: deadline + 1)
                return result

            patch.setattr(recovery, "_terminal_projection_settled", expire_after_read)
            assert recovery.repair_gateway_terminal_projections(paths, agent=None, deadline=deadline, page_report=page) == (0, [])
        assert page["budget_exhausted"] and page["scan_pending"]
        assert index.page("terminal") == (key,)
        assert io.read_json_snapshot(cursor).payload["last_name"] == canonical.name
        assert recovery.repair_gateway_terminal_projections(paths, agent=None) == (0, [])
        assert not index.page("terminal") and canonical.is_file()


def test_terminal_scan_progresses_past_one_busy_original_with_one_row_pages(paths):
    claims = sorted([_claim(paths), _claim(paths)], key=lambda claim: claim.request_id)
    for claim in claims:
        canonical = recovery.terminalize_gateway_request_file(
            paths, claim.path, paths.done, claim.request_id,
            terminal_response={"id": claim.request_id, "status": "done", "ok": True},
        )
        (paths.done / canonical.name).unlink()
    blocked, next_claim = claims
    with ThreadPoolExecutor(1) as pool, io.gateway_turn_transition(paths, blocked.request_id):
        for expected in (0, 1):
            result = pool.submit(
                recovery.repair_gateway_terminal_projections, paths, agent=None, limit=1, slice_ms=1000,
            ).result(timeout=5)
            assert result == (expected, [])
        assert not (paths.done / blocked.path.name).exists()
        assert (paths.done / next_claim.path.name).is_file()
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=1) == (1, [])
