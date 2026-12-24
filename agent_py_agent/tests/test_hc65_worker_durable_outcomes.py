"""以真实 Gateway 文件认领及回队入口验证业务前的等待责任。"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import recovery, request_context, request_ready_index
from agent_py_agent.agent.gateway_parts import request_worker as worker
from agent_py_agent.agent.gateway_parts.io import (
    gateway_turn_transition,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import (
    claim_request,
    settle_pending_stop_locked,
)
from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending
from agent_py_agent.agent.gateway_parts.request_execution import GatewayProjectionReadDeferred
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock
from agent_py_agent.tests.test_opus60_0b_admission import _ask, _enqueue
from agent_py_agent.tests.test_opus60_0b_admission import admission as admission
from agent_py_agent.tests.test_opus60_0b_admission import gateway as gateway


def test_published_claim_does_not_wait_for_legacy_discovery(gateway, admission, monkeypatch, tmp_path, product_clock):
    from agent_py_agent.agent.user_space import kept_files

    kept_files.export_all(gateway.paths.root, scope="gateway")
    with kept_files.writable_process_scope(False):
        paths = gateway.paths
        now = time.time()
        _enqueue(paths, _ask("published", now))
        stale_payload = _ask("stale", now - 5, owner="owner-s", session="stale")
        stale_path = _enqueue(paths, stale_payload)
        stale_path.write_text(json.dumps(dict(stale_payload, prompt="new file revision")), encoding="utf-8")
        legacy = paths.inbox / "legacy.json"
        legacy.write_text(json.dumps(_ask("legacy", now - 10, owner="owner-l", session="legacy")), encoding="utf-8")

        gate = worker.GatewayInboxScanGate()
        gate.ready_reconcile_in_background = True
        stale_hints = []
        gate.note_ready_stale = stale_hints.append
        entered, resume = Event(), Event()
        original_page = request_ready_index.directory_page
        maintenance_thread = None

        def discover_legacy():
            nonlocal maintenance_thread
            maintenance_thread = current_thread()
            return request_ready_index.reconcile_ready_slice(paths.inbox)

        def held_directory_page(directory, cookie, *, limit):
            # 只阻塞后台发现，保留派发线程自身有界的原件补核。
            if directory == paths.inbox and current_thread() is maintenance_thread:
                entered.set()
                resume.wait()
            return original_page(directory, cookie, limit=limit)

        monkeypatch.setattr(request_ready_index, "directory_page", held_directory_page)
        claims = []
        limits = worker.AdmissionLimits(user_inflight=1, global_inflight=5)

        def dispatch():
            return worker.dispatch_pending_requests(paths, limits, lambda claim, *_: claims.append(claim), scan_gate=gate)

        with ThreadPoolExecutor(max_workers=2) as pool:
            background = pool.submit(discover_legacy)
            try:
                entered.wait()
                first = pool.submit(dispatch)
                claimed_before_discovery = first.result()
                assert claimed_before_discovery == len(claims)
                assert not background.done()
                assert "published" in {claim.request_id for claim in claims}
                assert stale_hints == [("stale.json",)]
            finally:
                resume.set()
                background.result()

        gate.mark_ready_index_changed()
        claimed_after_discovery = dispatch()
        assert claimed_after_discovery == 3 - claimed_before_discovery
        assert sorted(claim.request_id for claim in claims) == ["legacy", "published", "stale"]
        stale = next(claim for claim in claims if claim.request_id == "stale")
        assert read_json_file(stale.path)["prompt"] == "new file revision"
        # 旧目录游标可能要先读完原页，再从新目录版本开始。
        later = paths.inbox / "after-sweep.json"
        later.write_text(json.dumps(_ask("after-sweep", now, owner="owner-later", session="later")), encoding="utf-8")
        for _ in range(3):
            if worker.dispatch_pending_requests(paths, limits, lambda claim, *_: claims.append(claim)):
                break
        else:
            pytest.fail("legacy request inserted after the sweep never became claimable")
        assert claims[-1].request_id == "after-sweep"

        # 一次性调用从无目录游标的冷根发现旧裸文件。
        direct_paths = gateway_paths_from_root(tmp_path / "one-shot-gateway")
        worker.ensure_gateway_folders(direct_paths)
        direct = direct_paths.inbox / "one-shot.json"
        direct.write_text(json.dumps(_ask("one-shot", now, owner="owner-once", session="once")), encoding="utf-8")
        assert worker.dispatch_pending_requests(direct_paths, limits, lambda claim, *_: claims.append(claim)) == 1
        assert claims[-1].request_id == "one-shot"


@pytest.mark.parametrize("deferred", ["history", "history_failure", "projection"])
def test_worker_requeues_unstarted_read_and_original_request_remains_cancellable(gateway, monkeypatch, deferred):
    now = time.time()
    paths = gateway.paths
    waiting = _ask("waiting", now - 90)
    if deferred != "projection":
        waiting["lease_epoch"] = 1
        resume = recovery.ProviderTransientResume(
            1, "PROVIDER_UNAVAILABLE", not_before_at=now - 40, first_failed_at=now - 120, deadline_at=now - 30,
        )
        waiting = recovery._provider_transient_requeued_payload(waiting, "waiting", "prior-attempt", resume)
        waiting.update(not_before_at=now - 5, history_preparation_first_deferred_at=now - 60,
                       history_preparation_retry_count=16)
    path = _enqueue(paths, waiting)
    claim = claim_request(paths, path)
    original = read_json_file(claim.path)
    invoked = []

    def defer(context):
        invoked.append(context.request_id)
        if deferred != "projection":
            raise GatewayHistoryPreparationPending(context.request_payload, gateway.thread_id, {
                "status": "running", "thread_id": gateway.thread_id, "required_revision": [None, None],
                "preflight_reason": "background_repair_pending",
            })
        raise GatewayProjectionReadDeferred(
            SimpleNamespace(request=context.request_payload, request_id=context.request_id),
            reason="projection_quota",
        )

    monkeypatch.setattr(worker, "_process_claimed_gateway_request", defer)
    assert worker._process_claimed_gateway_request_path(gateway.agent, paths, claim.path, "worker", claim=claim)
    assert invoked == ["waiting"]
    assert not claim.path.exists() and not (paths.terminal / path.name).exists()
    pending = read_json_file(path)
    assert pending["status"] == "pending"
    assert pending["lease_epoch"] == original["lease_epoch"]
    for key in ("id", "kind", "created_at", "priority", "request_fingerprint", "prompt"):
        assert pending.get(key) == original.get(key)
    if deferred != "projection":
        assert pending["history_preparation_first_deferred_at"] == waiting["history_preparation_first_deferred_at"]
        episode = pending["history_preparation_episode"]
        assert episode["status"] == "waiting"
        assert pending["active_turn_recovery"] == original["active_turn_recovery"]
        assert recovery.provider_retry_recovery_times(pending) == (now - 120, now - 30)
        assert claim_request(paths, path) is None
        assert worker.dispatch_pending_requests(
            paths, worker.AdmissionLimits(1, 1), lambda *_: pytest.fail("history wait consumed a worker slot"),
        ) == 0
        if deferred == "history_failure":
            code = "GATEWAY_HISTORY_LEDGER_REPLACED"
            assert recovery.rearm_history_preparation(
                paths, path, episode_id=episode["episode_id"], proof={
                    "status": "failed", "error_code": code, "thread_id": gateway.thread_id,
                    "episode_id": episode["episode_id"],
                    "owner_id": pending["owner_id"],
                    "wait_generation": episode["wait_generation"],
                    "waiting_required_revision": episode["required_revision"],
                },
            )
            monkeypatch.setattr(request_context, "history_repair_status", lambda *_args, **_kwargs: {"status": "failed"})
            failed_claim = claim_request(paths, path)
            assert worker._process_claimed_gateway_request_path(
                gateway.agent, paths, failed_claim.path, "worker", claim=failed_claim,
            )
            terminal = read_json_file(paths.terminal / path.name)
            assert terminal["terminal_response"]["error_code"] == code
            assert terminal["terminal_response"]["effect_scope"] == "history_preparation"
            assert terminal["terminal_response"]["effect_outcome"] == "not_started"
            assert invoked == ["waiting"]
            return
    else:
        assert pending["deferred_reason"] == "GATEWAY_PROJECTION_READ_DEFERRED"
    assert not read_json_file(paths.responses / path.name)

    with gateway_turn_transition(paths, path.stem):
        stopped = dict(pending, cancel_requested=True, cancel_requested_at=time.time(), turn_phase="closing")
        write_json_file_atomic(path, stopped)
        assert settle_pending_stop_locked(paths, path, stopped, conversation_store=gateway.store)
    assert not path.exists()
    terminal = read_json_file(paths.terminal / path.name)
    assert terminal["terminal_response"]["cancel_stage"] == "queued"
    assert invoked == ["waiting"]
