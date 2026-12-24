"""首次停止只对能核实的原代请求作证，队列坏行不能冒充全范围退出。"""
import json
from contextlib import contextmanager
from http.client import HTTPConnection

import pytest

from agent_py_agent.agent.gateway_parts import (
    control_service,
    request_active_index,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.input_delivery_service import read_gateway_input_receipt
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_gateway_client_history_healthy20 import case as case
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _receipt_path,
    _request,
    _settled,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


@pytest.fixture(autouse=True)
def _legacy_kept_files():
    with kept_files.writable_process_scope(False):
        yield


def _ask(gateway, request_label, conversation="c-1"):
    agent, paths, server = gateway
    conn = HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=10)
    try:
        headers = {"Content-Type": "application/json", "X-User-Id": "u-1", "X-Channel": "feishu",
                   "X-Conversation-Id": conversation, **GatewayClientCredentials(agent.home_paths.root).headers()}
        message = {"goal": request_label, "conversation_id": conversation, "delivery_intent": "queue",
                   "metadata": {"message_id": request_label}}
        conn.request("POST", "/ask", json.dumps(message), headers)
        response = conn.getresponse()
        reply = json.loads(response.read())
        assert response.status == 202, reply
    finally:
        conn.close()
    path = paths.inbox / f"{reply['request_id']}.json"
    record = read_json_file(path)
    assert record["id"] == reply["request_id"] and record["conversation"]["channel_conversation_id"] == conversation
    receipt = read_gateway_input_receipt(paths, path.stem, snapshot_only=True)
    assert receipt.request_id == path.stem and receipt.state == "queued"
    assert receipt.prepared_request["conversation"]["channel_conversation_id"] == conversation
    assert not record.get("cancel_requested")
    return path


def _post_stop(gateway):
    return _request(gateway, "POST", "/control", {"command": "/stop", "metadata": {"message_id": "freeze-queue"}})


@contextmanager
def _during_freeze(monkeypatch, modify):
    original_freeze = stop_convergence.freeze_stop_manifest

    def freeze(*args, **kwargs):
        with monkeypatch.context() as patch:
            modify(patch)
            return original_freeze(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(stop_convergence, "freeze_stop_manifest", freeze)
        yield


@contextmanager
def _one_unreadable_queue_record(monkeypatch, location_path):
    original = location_path.read_bytes()
    native = control_service.read_json_snapshot
    faults = []

    def real_corruption(path, **kwargs):
        if path != location_path or faults:
            return native(path, **kwargs)
        try:
            path.write_bytes(b'{"id":')
            report = native(path, **kwargs)
            faults.append(report.load_error)
            return report
        finally:
            path.write_bytes(original)

    with _during_freeze(monkeypatch, lambda patch: patch.setattr(control_service, "read_json_snapshot", real_corruption)):
        yield faults


@pytest.mark.parametrize("location", ["inbox", "processing"])
@pytest.mark.parametrize("conversation", ["c-1", "unrelated"], ids=["same-session", "foreign-session"])
def test_unreadable_original_request_does_not_certify_or_cancel_unknown_scope(gateway, monkeypatch, location, conversation):
    _, paths, _ = gateway
    known = _ask(gateway, "known-original")
    sibling = _ask(gateway, "second-original", conversation)
    location_path = sibling
    if location == "processing":
        claim = claim_request(paths, sibling)
        assert claim is not None
        location_path = claim.path
    original = location_path.read_bytes()
    with _one_unreadable_queue_record(monkeypatch, location_path) as faults:
        code, first = _post_stop(gateway)
    assert code in (200, 202)
    assert [(error["error_type"], error["recoverable"]) for error in faults] == [("JSONDecodeError", True)]
    assert _settled(gateway, known) and location_path.read_bytes() == original
    op = first["operation_id"]
    path = _receipt_path(gateway, op)
    manifest = read_json_file(path)["stop_manifest"]
    assert manifest["candidates"]["requests"] == manifest["acted"]["requests"] == [known.stem]
    foreign = conversation != "c-1"

    def verify(reply):
        assert reply["operation_id"] == op
        facts = reply["details"]["convergence"]
        assert facts["manifest_complete"] is foreign and manifest["complete"] is foreign
        assert facts["proofs"] == (_ALL_PROVEN if foreign else dict.fromkeys(_ALL_PROVEN, False))
        assert reply["delivery_status"] == ("accepted" if foreign else "unknown")
        assert (reply["control_state"] == "completed") is foreign

    replies = [first]
    stored = path.read_bytes()
    for _ in range(2):
        code, polled = _request(gateway, "GET", f"/control-status/{op}")
        assert code == 200 and path.read_bytes() == stored
        replies.append(polled)
    # 漏项确实仍可合法领取；新请求不属于原冻结范围，两者均不得在重放时被追停。
    if location == "inbox":
        claim = claim_request(paths, sibling)
        assert claim is not None
        location_path = claim.path
    later = _ask(gateway, "after-freeze")
    _, replay = _post_stop(gateway)
    replies.append(replay)
    assert read_json_file(path)["stop_manifest"]["candidates"] == manifest["candidates"]
    assert not read_json_file(location_path).get("cancel_requested")
    assert read_json_file(location_path)["status"] == "processing"
    assert later.is_file() and not read_json_file(later).get("cancel_requested")
    for reply in replies:
        verify(reply)


def test_single_unreadable_request_is_not_proof_that_nothing_was_running(gateway, monkeypatch):
    _, paths, _ = gateway
    only = _ask(gateway, "only-original")
    original = only.read_bytes()
    with _one_unreadable_queue_record(monkeypatch, only) as faults:
        code, reply = _post_stop(gateway)
    assert code in (200, 202) and len(faults) == 1 and faults[0]["error_type"] == "JSONDecodeError"
    op = reply["operation_id"]
    manifest = read_json_file(_receipt_path(gateway, op))["stop_manifest"]
    assert not any(manifest["candidates"].values()) and not any((manifest["acted"] or {}).values())
    assert only.read_bytes() == original
    claim = claim_request(paths, only)
    assert claim is not None and not read_json_file(claim.path).get("cancel_requested")
    _, polled = _request(gateway, "GET", f"/control-status/{op}")
    _, replay = _post_stop(gateway)
    for response in (reply, polled, replay):
        assert response["operation_id"] == op
        facts = response["details"]["convergence"]
        assert response["ok"] is False and response["delivery_status"] == "unknown", response
        assert response["control_state"] in {"physical_exit_unconfirmed", "stop_convergence_pending"}
        assert facts["manifest_complete"] is False and facts["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
    assert read_json_file(claim.path)["status"] == "processing"


@pytest.mark.parametrize("transition", ["inbox-to-processing", "processing-to-terminal"])
def test_original_queue_move_during_freeze_keeps_complete_and_preserves_generation(gateway, monkeypatch, transition):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.gateway_parts import request_worker

    agent, paths, _ = gateway
    known = _ask(gateway, "known-during-move")
    moving = _ask(gateway, "moving-at-first-stop")
    claim = None
    if transition == "processing-to-terminal":
        claim = claim_request(paths, moving)
        assert claim is not None
    observed_path = moving if claim is None else claim.path
    native = control_service.read_json_snapshot
    entered, resume = Event(), Event()

    def hold_target(patch):
        from threading import get_ident

        freeze_thread = get_ident()

        def wait_at_original(path, **kwargs):
            if get_ident() == freeze_thread and path == observed_path and not entered.is_set():
                entered.set()
                assert resume.wait(10), "未完成原请求的真实队列迁移"
            return native(path, **kwargs)

        patch.setattr(control_service, "read_json_snapshot", wait_at_original)

    with _during_freeze(monkeypatch, hold_target):
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(_post_stop, gateway)
            try:
                assert entered.wait(5), "首次停止没有观察到原始队列项"
                if claim is None:
                    claim = claim_request(paths, moving)
                    assert claim is not None and claim.path.is_file() and not moving.exists()
                else:
                    request_worker._finish_claimed_gateway_request(
                        paths, claim.path, claim.request_id,
                        {"id": claim.request_id, "status": "done", "ok": True, "response": "原请求成功完成"},
                        conversation_store=agent.conversation_store, execution_agent=agent,
                        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
                    )
                    terminal = paths.terminal / moving.name
                    finished = read_json_file(terminal)
                    assert not claim.path.exists() and finished["terminal_response"]["status"] == "done"
                    assert finished["execution_attempt_id"] == claim.execution_attempt_id
                    finished_bytes = terminal.read_bytes()
            finally:
                resume.set()
            code, reply = request.result(10)
    assert code in (200, 202) and _settled(gateway, known), reply
    receipt_path = _receipt_path(gateway, reply["operation_id"])
    manifest = read_json_file(receipt_path)["stop_manifest"]
    assert manifest["complete"] is True and reply["details"]["convergence"]["manifest_complete"] is True, reply
    assert known.stem in manifest["candidates"]["requests"] and known.stem in manifest["acted"]["requests"]
    if transition == "inbox-to-processing":
        assert moving.stem in manifest["candidates"]["requests"]
        assert manifest["stop_request_generations"][moving.stem][:2] == [claim.execution_attempt_id, claim.lease_epoch]
        assert moving.stem in manifest["acted"]["requests"] and read_json_file(claim.path)["cancel_requested"] is True
    else:
        assert terminal.read_bytes() == finished_bytes
    original = receipt_path.read_bytes()
    code, polled = _request(gateway, "GET", f"/control-status/{reply['operation_id']}")
    assert code == 200 and polled["operation_id"] == reply["operation_id"]
    assert polled["details"]["convergence"]["manifest_complete"] is True and receipt_path.read_bytes() == original


def test_unavailable_processing_directory_cannot_certify_or_refreeze_scope(gateway, monkeypatch):
    import errno
    import os

    _, paths, _ = gateway
    known = _ask(gateway, "known-before-directory-error")
    hidden = _ask(gateway, "already-processing-at-freeze")
    claim = claim_request(paths, hidden)
    assert claim is not None and claim.path.parent == paths.processing
    old = claim.path.read_bytes()
    # 模拟已有队列在冷进程中重开，首个原生接单的本进程空库证明不得跨重启沿用。
    monkeypatch.setattr(request_active_index, "_PASSES", {})
    native = os.scandir
    failed = []

    def refuse_one_scan(patch):
        from threading import get_ident

        freeze_thread = get_ident()

        def denied_once(path):
            if (get_ident() == freeze_thread and not failed and isinstance(path, (str, bytes, os.PathLike))
                    and os.path.normpath(os.fsdecode(path)) == os.fspath(paths.processing)):
                failed.append(paths.processing)
                raise PermissionError(errno.EACCES, "拒绝枚举原处理队列", path)
            return native(path)

        patch.setattr(os, "scandir", denied_once)

    with _during_freeze(monkeypatch, refuse_one_scan):
        code, first = _post_stop(gateway)
    assert code in (200, 202) and failed == [paths.processing] and _settled(gateway, known), first
    op = first["operation_id"]
    receipt = _receipt_path(gateway, op)
    manifest = read_json_file(receipt)["stop_manifest"]
    assert manifest["complete"] is False and known.stem in manifest["acted"]["requests"]
    assert hidden.stem not in manifest["candidates"]["requests"] and claim.path.read_bytes() == old

    def verify(reply):
        assert reply["operation_id"] == op and reply["control_state"] != "completed", reply
        assert reply["delivery_status"] == "unknown"
        facts = reply["details"]["convergence"]
        assert facts["manifest_complete"] is False and facts["proofs"] == dict.fromkeys(_ALL_PROVEN, False)

    verify(first)
    before = receipt.read_bytes()
    for _ in range(2):
        code, polled = _request(gateway, "GET", f"/control-status/{op}")
        assert code == 200 and receipt.read_bytes() == before
        verify(polled)
    late = _ask(gateway, "later-after-directory-error")
    late_bytes = late.read_bytes()
    _, replay = _post_stop(gateway)
    verify(replay)
    assert read_json_file(receipt)["stop_manifest"]["candidates"] == manifest["candidates"]
    assert claim.path.read_bytes() == old and late.read_bytes() == late_bytes


def test_preexisting_unreadable_processing_prevents_empty_index_birth_proof(gateway):
    _, paths, _ = gateway
    legacy = paths.processing / "existing-legacy-row.json"
    legacy.write_bytes(b"{truncated")
    known = _ask(gateway, "native-after-legacy-processing")
    code, reply = _post_stop(gateway)
    assert code in (200, 202) and _settled(gateway, known), reply
    assert reply["control_state"] != "completed" and reply["delivery_status"] == "unknown", reply
    convergence = reply["details"]["convergence"]
    assert not convergence["manifest_complete"] and convergence["proofs"] == dict.fromkeys(_ALL_PROVEN, False)
    receipt = read_json_file(_receipt_path(gateway, reply["operation_id"]))["stop_manifest"]
    assert receipt["candidates"]["requests"] == receipt["acted"]["requests"] == [known.stem]
    assert legacy.read_bytes() == b"{truncated"


def test_cold_queue_cannot_use_later_subset_after_processing_move(gateway, monkeypatch):
    import os
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident

    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.gateway_parts.recovery import (
        ProviderTransientResume,
        requeue_provider_transient_processing,
    )

    agent, paths, _ = gateway
    known = _ask(gateway, "known-in-cold-inbox")
    moving = _ask(gateway, "processing-before-cold-freeze")
    original = claim_request(paths, moving)
    assert original is not None
    monkeypatch.setattr(request_active_index, "_PASSES", {})
    scanned_inbox, continue_scan = Event(), Event()
    native_scan = os.scandir

    def hold_processing_scan(patch):
        freeze_thread = get_ident()

        def pause(path):
            if get_ident() == freeze_thread and path == paths.processing and not scanned_inbox.is_set():
                scanned_inbox.set()
                assert continue_scan.wait(10)
            return native_scan(path)

        patch.setattr(os, "scandir", pause)

    with _during_freeze(monkeypatch, hold_processing_scan), ThreadPoolExecutor(1) as workers:
        stop = workers.submit(_post_stop, gateway)
        try:
            assert scanned_inbox.wait(5)
            resume = ProviderTransientResume(
                0, "PROVIDER_RETRY_BLOCKED", agent.conversation_store, not_before_at=time.time(),
                expected_execution_attempt_id=original.execution_attempt_id, expected_lease_epoch=original.lease_epoch,
                admission_deferred=True,
            )
            assert requeue_provider_transient_processing(paths, original.path, original.request_id, resume)
            successor = claim_request(paths, moving)
            assert successor is not None and successor.lease_epoch > original.lease_epoch
            request_worker._finish_claimed_gateway_request(
                paths, successor.path, successor.request_id, {"id": successor.request_id, "status": "done", "ok": True},
                conversation_store=agent.conversation_store, execution_agent=agent,
                expected_execution_attempt_id=successor.execution_attempt_id, expected_lease_epoch=successor.lease_epoch,
            )
            terminal = paths.terminal / moving.name
            terminal_bytes = terminal.read_bytes()
        finally:
            continue_scan.set()
        code, reply = stop.result(timeout=10)
    assert code in (200, 202) and _settled(gateway, known), reply
    assert reply["control_state"] != "completed" and reply["delivery_status"] == "unknown", reply
    manifest = read_json_file(_receipt_path(gateway, reply["operation_id"]))["stop_manifest"]
    assert manifest["complete"] is False and "pending_queue_coverage" not in manifest
    assert manifest["candidates"]["requests"] == manifest["acted"]["requests"] == [known.stem]
    assert terminal.read_bytes() == terminal_bytes


def test_later_same_scope_request_lock_is_never_borrowed_by_original_stop(gateway, monkeypatch):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event, get_ident

    from agent_py_agent.agent.gateway_parts import io

    _, paths, _ = gateway
    original = _ask(gateway, "queued-before-original-freeze")
    freeze_finished = Future()
    allow_effect = Event()
    locked = Event()
    unlock = Event()
    attempts = []
    native_freeze = stop_convergence.freeze_stop_manifest
    native_path = io._turn_transition_path

    def pause_after_freeze(*args, **kwargs):
        manifest = native_freeze(*args, **kwargs)
        if not freeze_finished.done():
            freeze_finished.set_result((get_ident(), tuple(manifest["candidates"]["requests"])))
            assert allow_effect.wait(10), "冻结后等待同会话后来请求入队"
        return manifest

    def observe_transition(roots, request_id):
        # 此处是阻塞和非阻塞 T 入口的共同路径解析；记录后仍调用真正的取锁流程。
        if (allow_effect.is_set() and freeze_finished.done()
                and (get_ident() == freeze_finished.result()[0] or stop_convergence.frozen_stop_request_delivery())):
            attempts.append(request_id)
        return native_path(roots, request_id)

    def hold_later(request_id):
        with io.gateway_turn_transition(paths, request_id):
            locked.set()
            unlock.wait()

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as workers:
        patch.setattr(stop_convergence, "freeze_stop_manifest", pause_after_freeze)
        patch.setattr(io, "_turn_transition_path", observe_transition)
        stopped = workers.submit(_post_stop, gateway)
        try:
            _, selected = freeze_finished.result(timeout=10)
            assert selected == (original.stem,)
            later = _ask(gateway, "same-session-after-original-freeze")
            later_bytes = later.read_bytes()
            holder = workers.submit(hold_later, later.stem)
            assert locked.wait(5)
            allow_effect.set()
            code, reply = stopped.result(timeout=10)
            assert original.stem in attempts and later.stem not in attempts, attempts
            assert code == 200 and reply["control_state"] == "completed" and reply["delivery_status"] == "accepted", reply
            facts = reply["details"]["convergence"]
            assert facts["manifest_complete"] is True and facts["proofs"] == _ALL_PROVEN
            assert _settled(gateway, original) and later.read_bytes() == later_bytes
        finally:
            allow_effect.set()
            unlock.set()
        holder.result(timeout=5)

    op = reply["operation_id"]
    receipt = _receipt_path(gateway, op)
    manifest = read_json_file(receipt)["stop_manifest"]
    assert manifest["candidates"]["requests"] == manifest["acted"]["requests"] == [original.stem]
    before = receipt.read_bytes()
    code, polled = _request(gateway, "GET", f"/control-status/{op}")
    assert code == 200 and polled["operation_id"] == op and polled["details"]["convergence"]["proofs"] == _ALL_PROVEN
    assert receipt.read_bytes() == before and later.read_bytes() == later_bytes


def test_warm_original_owner_freeze_reads_one_owner_despite_many_foreign_http_requests(case, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_active_index as index
    from agent_py_agent.agent.gateway_parts.request_owner_binding import frozen_request_owner
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
    from agent_py_agent.tests.test_gateway_client_history_healthy20 import post
    from agent_py_agent.tests.test_s5_1_status_active_index import _drain

    paths = case.server.paths
    scope_id = "same-shared-name"
    budget = 4
    monkeypatch.setattr(stop_convergence, "_STOP_MANIFEST_TARGET_LIMIT_RECORDS", budget)

    def send(actor, route, body):
        return post(case, {"conversation_id": scope_id, **body}, actor=actor, path=route, timeout=10,
                    headers=(("X-Conversation-Id", scope_id),))

    def ask(actor, message):
        code, body = send(actor, "/ask", {"goal": message, "delivery_intent": "queue", "metadata": {"message_id": message}})
        assert code == 202, body
        path = paths.inbox / f"{body['request_id']}.json"
        row = read_json_file(path)
        receipt = read_gateway_input_receipt(paths, path.stem, snapshot_only=True)
        owner = OwnerIdentity.provider_user("local", actor)
        assert receipt.request_id == path.stem and receipt.state == "queued"
        assert frozen_request_owner(row) == frozen_request_owner(receipt.prepared_request) == owner
        assert row["conversation"]["channel_conversation_id"] == scope_id and not row.get("cancel_requested")
        return path, owner

    foreign = {}
    original_read = control_service.read_json_snapshot
    measurements = []
    for population in (0, budget * 4 + 1):
        for n in range(population):
            path, _ = ask(f"foreign-{n}", f"foreign-admission-{n}")
            foreign[path] = path.read_bytes()
        wanted, owner = ask("alice", f"own-admission-{population}")
        _drain(paths)
        scope = control_service.GatewayControlScope("alice", "local", scope_id, resolved_owner=owner)
        shards = (*index.status_scope_shards(scope), "unreadable:", "corrupt:")
        window = index.read_active_shards(paths.inbox, shards, limit=budget)
        assert not window.gap and window.names == (wanted.name,) and window.generation, window
        assert index.read_active_frontiers(paths.inbox, shards) == (window.generation, window.committed)

        opened = []

        def counted(path, **kwargs):
            if path.parent in (paths.inbox, paths.processing) and kwargs.get("context") == "gateway.control.request.read":
                opened.append(path)
            return original_read(path, **kwargs)

        with _during_freeze(monkeypatch, lambda patch: patch.setattr(control_service, "read_json_snapshot", counted)):
            code, reply = send("alice", "/control", {"command": "/stop", "metadata": {"message_id": f"stop-{population}"}})
        assert code == 200 and reply["delivery_status"] == "accepted" and reply["control_state"] == "completed", reply
        proofs = reply["details"]["convergence"]
        assert proofs["manifest_complete"] is True and proofs["proofs"] == _ALL_PROVEN
        gateway = (case.server.agent, paths, case.server)
        manifest = read_json_file(_receipt_path(gateway, reply["operation_id"]))["stop_manifest"]
        assert manifest["candidates"]["requests"] == manifest["acted"]["requests"] == [wanted.stem]
        assert _settled(gateway, wanted) and all(path.read_bytes() == before for path, before in foreign.items())
        assert opened and set(opened) == {wanted}, opened
        measurements.append(len(opened))
    assert measurements[0] == measurements[1], measurements


@pytest.mark.parametrize("processing", [False, True], ids=["inbox", "processing"])
@pytest.mark.parametrize("session", ["c-1", "c-2"], ids=["same-session", "foreign-session"])
def test_stop_freeze_returns_with_known_cancelled_while_sibling_json_writer_is_held(
    gateway, monkeypatch, processing, session, record_property,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic

    from agent_py_agent.agent.gateway_parts import http_lanes, io

    _, paths, _ = gateway
    own = _ask(gateway, "known-stop")
    sibling = _ask(gateway, "locked-at-freeze", session)
    if processing:
        claim = claim_request(paths, sibling)
        assert claim is not None
        sibling = claim.path
    before = sibling.read_bytes()
    holding, release = Event(), Event()

    def hold_writer(record):
        holding.set()
        assert release.wait(8), "停止操作没有在原 HTTP 截止内返回"
        return record

    # 缩短原 HTTP 截止以测得失败分支，不改变 JSON 锁、冻结和实际取消的运行方式。
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", 2.0)
    with ThreadPoolExecutor(1) as writers:
        writer = writers.submit(io.update_json_file_atomic, sibling, hold_writer, require_existing=True)
        try:
            assert holding.wait(4)
            assert io.read_json_file_report(sibling, blocking=False).lock_busy
            started = monotonic()
            code, first = _post_stop(gateway)
            elapsed = monotonic() - started
            record_property("stop_http_ms", round(elapsed * 1000, 1))
            assert code in (200, 202), (code, first, elapsed)
            assert not writer.done() and io.read_json_file_report(sibling, blocking=False).lock_busy
            assert sibling.read_bytes() == before
            op = first["operation_id"]
            foreign = session != "c-1"
            receipt_path = _receipt_path(gateway, op)
            manifest = read_json_file(receipt_path)["stop_manifest"]
            assert manifest["complete"] is True
            saved = receipt_path.read_bytes()
            status, replay = _request(gateway, "GET", f"/control-status/{op}")
            assert status == 200 and receipt_path.read_bytes() == saved
            if foreign:
                assert _settled(gateway, own)
                assert manifest["candidates"]["requests"] == manifest["acted"]["requests"] == [own.stem]
                for reply in (first, replay):
                    assert reply["operation_id"] == op
                    convergence = reply["details"]["convergence"]
                    assert convergence["manifest_complete"] is True
                    assert convergence["proofs"] == _ALL_PROVEN
                    assert reply["delivery_status"] == "accepted"
                    assert reply["control_state"] == "completed"
            else:
                # F01: 正常写锁短暂占用不能将同会话原件从冻结清单丢弃；发现快照保留完整原代，待释锁后同操作送达。
                assert sorted(manifest["candidates"]["requests"]) == sorted([own.stem, sibling.stem])
                assert sorted(manifest["stop_requests"]) == sorted([own.stem, sibling.stem])
                assert manifest["pending_first_delivery"] is True
                for reply in (first, replay):
                    assert reply["operation_id"] == op
                    assert reply["delivery_status"] == "unknown"
                    assert reply["control_state"] == "prepared"
        finally:
            release.set()
        writer.result(timeout=4)
    if session != "c-1":
        assert sibling.read_bytes() == before and not read_json_file(sibling).get("cancel_requested")
    else:
        code, after = _post_stop(gateway)
        assert code in (200, 202) and after["operation_id"] == op, after
        assert _settled(gateway, own)
        if processing:
            assert read_json_file(sibling).get("cancel_requested") is True
            assert read_json_file(sibling).get("tool_stop_fence") == op
        else:
            assert _settled(gateway, sibling)
            assert after["control_state"] == "completed"
            assert after["details"]["convergence"]["proofs"] == _ALL_PROVEN
