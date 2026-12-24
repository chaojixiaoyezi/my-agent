"""原终答补交和执行期锚点的本地持久往返。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing

from agent_py_agent.agent.gateway_parts import GatewayAskParams, gateway_paths, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.durable_commit import (
    TERMINAL_COMMIT_TOKEN,
    terminal_confirmation_path,
)
from agent_py_agent.agent.gateway_parts.io import (
    gateway_request_deadline_scope,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path
from agent_py_agent.agent.gateway_parts.queue_service import (
    GatewayArchiveDisposition,
    archive_request,
    claim_request,
)
from agent_py_agent.agent.gateway_parts.recovery import (
    ProviderTransientResume,
    acknowledge_history_preparation,
    acknowledge_provider_retry_episode,
    provider_retry_episode,
    rearm_history_preparation,
    recover_gateway_processing_requests,
    recover_gateway_processing_requests_report,
    repair_gateway_terminal_projections,
    requeue_current_processing_request,
    requeue_provider_transient_processing,
)
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_binding import GatewayActiveTurnTransition
from agent_py_agent.agent.gateway_parts.terminal_closeout_intent import (
    clear_committed_terminal_closeout,
    read_terminal_closeout,
    retain_terminal_closeout,
    terminal_closeout_attempt,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_local_store_gateway_recovery import (
    _ensure_gateway_dirs,
    _make_recovery_agent,
)


def _claim(tmp_path):
    agent = _make_recovery_agent(tmp_path)
    paths = gateway_paths(agent)
    _ensure_gateway_dirs(paths)
    request_id, inbox, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="核对原请求", save=False))
    claim = claim_request(paths, inbox)
    assert claim is not None and request_id == claim.request_id
    return agent, paths, claim


def test_busy_write_ahead_index_defers_original_terminal_without_second_execution(tmp_path):
    with kept_files.writable_process_scope(False):
        agent, paths, claim = _claim(tmp_path)
        request = read_json_file(claim.path)
        request_id = claim.request_id
        response = {"id": request_id, "ok": True, "status": "done", "response": "原终答"}
        retain_terminal_closeout(paths, request, response)
        index = RecoveryPendingIndex(paths.root)
        index.refresh("terminal", paths.terminal)
        canonical = paths.terminal / claim.path.name
        with closing(sqlite3.connect(index.path)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            with gateway_request_deadline_scope(0.05, cleanup=True):
                result = archive_request(paths, claim.path, paths.done, request_id, terminal_response=response,
                                         expected_execution_attempt_id=claim.execution_attempt_id,
                                         expected_lease_epoch=claim.lease_epoch)
            assert time.monotonic() - started < 1.0
            assert result.disposition == GatewayArchiveDisposition.RETRYABLE_IO
            assert not canonical.exists()
            assert read_terminal_closeout(paths, request)[1] == response
            lock.rollback()
        with terminal_closeout_attempt(paths, request_id, claim.execution_attempt_id) as acquired:
            assert acquired
            assert recover_gateway_processing_requests(paths, agent=agent)["archived"] == 0
        assert recover_gateway_processing_requests(paths, agent=agent)["archived"] == 1
        record = read_json_file(canonical)
        assert record["terminal_response"] == response
        assert record[TERMINAL_COMMIT_TOKEN]
        assert not claim.path.exists()
        assert read_terminal_closeout(paths, request) is None
        assert recover_gateway_processing_requests(paths, agent=agent)["archived"] == 0


def test_legacy_chunk_migration_keeps_proof_and_commit_token(tmp_path):
    agent, paths, claim = _claim(tmp_path)
    request_id = claim.request_id
    source = gateway_chunk_path(paths, request_id)
    source.write_text('{"seq":1}\n', encoding="utf-8")
    response = {"id": request_id, "ok": True, "status": "done", "response": "原终答"}
    result = archive_request(paths, claim.path, paths.done, request_id, terminal_response=response,
                             expected_execution_attempt_id=claim.execution_attempt_id,
                             expected_lease_epoch=claim.lease_epoch)
    assert result.terminal_committed
    canonical = result.terminal_path
    original = read_json_file(canonical)
    parent = original.get("conversation_runtime", {}).get("task_id") or request_id
    proof = {"schema_version": "gateway_capability_closeout.v1", "request_id": request_id,
             "owner_id": agent.home_paths.owner_id, "parent_task_id": parent,
             "reason": "parent_turn_ended", "acknowledged": True, "requests": {}, "terminal_response": response,
             **{key: original[key] for key in ("execution_attempt_id", "lease_epoch", "lease_owner")}}
    chunk = paths.done / source.name
    wrong = dict(original, capability_closeout=proof,
                 terminal_response=dict(response, chunk_stream_path=str(paths.failed / source.name)))
    write_json_file_atomic(canonical, wrong)
    _, errors = repair_gateway_terminal_projections(paths, agent=agent)
    assert errors[0]["quarantined"] is True
    assert recover_gateway_processing_requests(paths, agent=agent)["requeued"] == 0
    assert read_json_file(canonical)["terminal_response"] == wrong["terminal_response"]

    old = dict(original, capability_closeout=proof, terminal_response=dict(response, chunk_stream_path=str(chunk)))
    write_json_file_atomic(canonical, old)
    for _ in range(3):
        repaired, errors = repair_gateway_terminal_projections(paths, agent=agent)
        assert not errors
        if repaired:
            break
    assert repaired == 1
    migrated = read_json_file(canonical)
    assert migrated[TERMINAL_COMMIT_TOKEN] == original[TERMINAL_COMMIT_TOKEN]
    assert migrated["capability_closeout"] == proof
    assert migrated["terminal_response"] == response
    assert migrated["terminal_response_migration"]["previous_sha256"] != migrated["terminal_response_migration"]["verified_sha256"]
    assert chunk.read_text(encoding="utf-8") == '{"seq":1}\n'
    assert read_json_file(paths.responses / claim.path.name)["chunk_stream_path"] == str(chunk)


def test_provider_episode_admission_does_not_start_budget_and_success_clears_exact_episode(tmp_path):
    _, paths, first = _claim(tmp_path)
    rid = first.request_id
    now = time.time()
    assert requeue_provider_transient_processing(paths, first.path, rid, ProviderTransientResume(
        0, "PROVIDER_UNAVAILABLE", not_before_at=now, expected_execution_attempt_id=first.execution_attempt_id,
        expected_lease_epoch=first.lease_epoch, logical_call_id="model-call", episode_generation=1,
        admission_deferred=True,
    ))
    pending = paths.inbox / first.path.name
    second = claim_request(paths, pending)
    assert second is not None
    episode = provider_retry_episode(read_json_file(second.path))
    assert episode == {"logical_call_id": "model-call", "episode_generation": 1,
                       "first_failed_at": 0.0, "deadline_at": None, "resume_count": 0}
    assert not acknowledge_provider_retry_episode(paths, second.path, rid, execution_attempt_id=first.execution_attempt_id,
                                                 lease_epoch=first.lease_epoch, logical_call_id="model-call",
                                                 episode_generation=1)
    assert not acknowledge_provider_retry_episode(paths, second.path, rid, execution_attempt_id=second.execution_attempt_id,
                                                 lease_epoch=second.lease_epoch, logical_call_id="model-call",
                                                 episode_generation=2)
    assert acknowledge_provider_retry_episode(paths, second.path, rid, execution_attempt_id=second.execution_attempt_id,
                                             lease_epoch=second.lease_epoch, logical_call_id="model-call",
                                             episode_generation=1)
    assert provider_retry_episode(read_json_file(second.path)) is None


def test_history_preparation_exhaustion_waits_and_requires_same_thread_coverage(tmp_path):
    agent, paths, first = _claim(tmp_path)
    rid = first.request_id
    source = read_json_file(first.path)
    first_deferred_at = time.time() - 45
    conversation_claim = {"schema_version": "gateway_conversation_claim.v1",
                          "request_id": rid, "task_id": f"gateway:{rid}", "thread_id": "thread-a"}
    write_json_file_atomic(first.path, dict(source, history_preparation_first_deferred_at=first_deferred_at,
                                            conversation_claim=conversation_claim))
    transition = GatewayActiveTurnTransition(first.path, rid, first.execution_attempt_id)
    required = [None, [1, 2, 3, 4, 5, 6]]
    progress = {"status": "running", "thread_id": "thread-a", "required_revision": required,
                "error_code": "GATEWAY_HISTORY_PREPARATION_PENDING",
                "owner_id": agent.home_paths.owner_id}
    now = time.time()
    assert requeue_current_processing_request(paths, first, transition, preserve_priority=True,
                                               history_preparation=progress)
    pending = paths.inbox / first.path.name
    payload = read_json_file(pending)
    assert payload["not_before_at"] == 0.0
    assert payload["history_preparation_first_deferred_at"] == first_deferred_at
    assert payload["conversation_claim"] == conversation_claim
    assert payload["owner_id"] == agent.home_paths.owner_id
    assert payload["host_request_owner.v1"] == {"provider": "local", "owner_kind": "main", "owner_id": "main"}
    episode = payload["history_preparation_episode"]
    assert episode["status"] == "waiting" and episode["wait_generation"] == 1
    assert claim_request(paths, pending) is None
    assert claim_request(paths, pending, claim_mode="inline_direct") is None
    proof = dict(progress, status="ready", covered_revision=required, waiting_required_revision=required,
                 wait_generation=episode["wait_generation"], episode_id=episode["episode_id"])
    assert not rearm_history_preparation(paths, pending, episode_id=episode["episode_id"],
                                         proof=dict(proof, covered_revision=[None, None]))
    assert not rearm_history_preparation(paths, pending, episode_id=episode["episode_id"],
                                         proof=dict(proof, wait_generation=2))
    assert not rearm_history_preparation(paths, pending, episode_id=episode["episode_id"],
                                         proof=dict(proof, owner_id="local/wrong-owner"))
    assert rearm_history_preparation(paths, pending, episode_id=episode["episode_id"], proof=proof)
    assert not rearm_history_preparation(paths, pending, episode_id=episode["episode_id"], proof=proof)
    second = claim_request(paths, pending)
    assert second is not None
    payload = read_json_file(second.path)
    assert payload["first_claimed_at"] == source["first_claimed_at"]
    assert payload["attempt_ready_at"] >= now
    assert payload["history_preparation_episode"]["episode_id"] == episode["episode_id"]
    assert not acknowledge_history_preparation(paths, second, proof=dict(proof, thread_id="thread-b"))
    assert not acknowledge_history_preparation(paths, second, proof=dict(proof, covered_revision=[None, None]))
    transition = GatewayActiveTurnTransition(second.path, rid, second.execution_attempt_id)
    assert requeue_current_processing_request(paths, second, transition, preserve_priority=True,
                                               history_preparation=progress)
    assert read_json_file(pending)["history_preparation_episode"]["wait_generation"] == 2
    assert not rearm_history_preparation(paths, pending, episode_id=episode["episode_id"], proof=proof)
    advanced = [None, [1, 2, 4, 5, 6, 7]]
    proof = dict(proof, wait_generation=2, required_revision=advanced, covered_revision=advanced)
    assert rearm_history_preparation(paths, pending, episode_id=episode["episode_id"], proof=proof)
    third = claim_request(paths, pending)
    assert third is not None
    assert acknowledge_history_preparation(paths, third, proof=proof)
    result = read_json_file(third.path)
    assert "history_preparation_episode" not in result
    assert "history_preparation_retry_count" not in result
    assert "history_preparation_first_deferred_at" not in result


def test_closeout_does_not_reuse_a_stale_owner_epoch(tmp_path):
    from agent_py_agent.agent.user_space.owner_epoch import activate_owner_epoch

    agent, paths, claim = _claim(tmp_path)
    agent.config.owner_epoch_fence_enabled = True
    repository = agent.subagents.runtime_db
    original_epoch = activate_owner_epoch(repository)
    request = read_json_file(claim.path)
    response = {"id": claim.request_id, "ok": True, "status": "done", "response": "旧执行代次的结果"}
    retain_terminal_closeout(paths, request, response, owner_epoch=original_epoch)
    assert activate_owner_epoch(repository) > original_epoch
    recovered = recover_gateway_processing_requests_report(paths, agent=agent)
    assert recovered.summary["archived"] == 0
    assert recovered.summary["requeued"] == 0
    assert recovered.load_errors[0]["error_type"] == "StaleOwnerEpoch"
    assert claim.path.is_file()
    assert not (paths.terminal / claim.path.name).exists()
    assert read_terminal_closeout(paths, request, include_owner_epoch=True)[1:] == (response, original_epoch)


def test_original_intent_outlives_visible_canonical_until_sync_confirmation(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import recovery

    with kept_files.writable_process_scope(False):
        agent, paths, claim = _claim(tmp_path)
        request = read_json_file(claim.path)
        rid = claim.request_id
        response = {"id": rid, "ok": True, "status": "done", "response": "同一份终态"}
        intent = retain_terminal_closeout(paths, request, response)
        expected = {"expected_execution_attempt_id": claim.execution_attempt_id,
                    "expected_lease_epoch": claim.lease_epoch}
        conflict = archive_request(paths, claim.path, paths.done, rid, terminal_response=dict(response, response="改写"), **expected)
        assert conflict.disposition == GatewayArchiveDisposition.CONFLICT
        assert read_json_file(claim.path) == request

        def fail_sync(*args, **kwargs):
            raise BlockingIOError("模拟规范终态可见、持久确认尚未落盘")

        with monkeypatch.context() as patch:
            patch.setattr(recovery, "_confirm_terminal_durability", fail_sync)
            pending = archive_request(paths, claim.path, paths.done, rid, terminal_response=response, **expected)
        assert pending.disposition == GatewayArchiveDisposition.RETRYABLE_IO
        canonical = paths.terminal / claim.path.name
        token = read_json_file(canonical)[TERMINAL_COMMIT_TOKEN]
        assert not clear_committed_terminal_closeout(paths, request, intent)
        assert intent.is_file() and not terminal_confirmation_path(canonical).exists()
        assert recover_gateway_processing_requests(paths, agent=agent)["archived"] == 1
        assert read_json_file(canonical)[TERMINAL_COMMIT_TOKEN] == token
        assert read_json_file(terminal_confirmation_path(canonical))[TERMINAL_COMMIT_TOKEN] == token
        assert not intent.exists()



def test_history_waiting_remains_cancellable_without_rearm_after_restart(tmp_path):
    from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    agent, paths, claim = _claim(tmp_path)
    rid = claim.request_id
    source = read_json_file(claim.path)
    write_json_file_atomic(claim.path, dict(source, history_preparation_first_deferred_at=time.time() - 45))
    transition = GatewayActiveTurnTransition(claim.path, rid, claim.execution_attempt_id)
    required = [None, [1, 2, 3, 4, 5, 6]]
    progress = {"status": "running", "thread_id": "thread-a", "required_revision": required,
                "owner_id": agent.home_paths.owner_id}
    assert requeue_current_processing_request(paths, claim, transition, preserve_priority=True,
                                               history_preparation=progress)
    reopened = gateway_paths_from_root(paths.root)
    pending = reopened.inbox / claim.path.name
    waiting = read_json_file(pending)
    assert claim_request(reopened, pending) is None
    with gateway_turn_transition(reopened, rid):
        cancelled = dict(waiting, cancel_requested=True, cancel_requested_at=time.time(), turn_phase="closing")
        write_json_file_atomic(pending, cancelled)
    episode = waiting["history_preparation_episode"]
    proof = dict(progress, status="ready", waiting_required_revision=required, covered_revision=required,
                 wait_generation=episode["wait_generation"], episode_id=episode["episode_id"])
    assert not rearm_history_preparation(reopened, pending, episode_id=episode["episode_id"], proof=proof)
    assert claim_request(reopened, pending) is None
    response = read_json_file(reopened.terminal / pending.name)["terminal_response"]
    assert response["status"] == "cancelled" and response["cancel_stage"] == "queued"
    assert not pending.exists() and not (reopened.processing / pending.name).exists()


def test_ready_publication_wakes_only_after_native_file_lock_is_released(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import pytest

    from agent_py_agent.agent.gateway_parts import io
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.request_event_hub import subscribe_dispatch_ready

    paths = gateway_paths_from_root(tmp_path / "gateway")
    target = paths.inbox / "gwreq-ready-file.json"
    payload = {"id": target.stem, "kind": "ask", "status": "pending", "created_at": time.time()}
    wakes = []

    with ThreadPoolExecutor(max_workers=1) as observer:
        def wake():
            report = observer.submit(io.read_json_file_report, target, blocking=False).result(timeout=2)
            wakes.append((report.lock_busy, report.load_error, report.payload.get("body")))

        unsubscribe = subscribe_dispatch_ready(paths, wake)
        try:
            write_json_file_atomic(target, dict(payload, body="已入队"))
            assert wakes == [(False, None, "已入队")]

            io.update_json_file_atomic(target, lambda row: row)
            io.update_json_file_atomic(target, lambda row: dict(row, body="元数据更新"))
            assert len(wakes) == 1

            io.update_json_file_atomic(target, lambda row: dict(row, not_before_at=time.time() + 3600))
            assert len(wakes) == 1
            io.update_json_file_atomic(target, lambda row: dict(row, not_before_at=0, body="已就绪"))
            assert wakes[-1] == (False, None, "已就绪") and len(wakes) == 2

            def fail_publication(*args, **kwargs):
                raise OSError("模拟原 JSON 写入失败")

            with monkeypatch.context() as patch:
                patch.setattr(io, "write_private_json_file_atomic_no_newline_unlocked", fail_publication)
                with pytest.raises(OSError, match="原 JSON 写入失败"):
                    io.update_json_file_atomic(target, lambda row: dict(row, body="未写入"))
                with pytest.raises(OSError, match="原 JSON 写入失败"):
                    write_json_file_atomic(target, dict(payload, body="未写入"))
            assert read_json_file(target)["body"] == "已就绪"
            assert len(wakes) == 2
        finally:
            unsubscribe()
