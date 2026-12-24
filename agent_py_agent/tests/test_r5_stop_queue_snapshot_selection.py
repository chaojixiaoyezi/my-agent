"""R5-F01 回归：/stop 队列发现用受信根无跟随原子快照读取，短锁不漏冻结目标且送达仍在执行锁内重验。"""
from __future__ import annotations

import errno
import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import (
    control_operation_service as operations,
)
from agent_py_agent.agent.gateway_parts import (
    control_service,
    io,
    request_active_index,
    request_ready_index,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    read_gateway_input_receipt,
)
from agent_py_agent.agent.gateway_parts.io import (
    locked_file_transition,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery import (
    ProviderTransientResume,
    requeue_provider_transient_processing,
)
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling import pty_sessions as pty
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_middleware
from agent_py_agent.tests.test_gateway_client_history_healthy20 import case as case
from agent_py_agent.tests.test_gateway_client_history_healthy20 import post
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _post
from agent_py_agent.tests.test_pty_turn_lifecycle import _long_command
from agent_py_agent.tests.test_pty_turn_lifecycle import _unsandboxed_spawn as _unsandboxed_spawn
from agent_py_agent.tests.test_r4_c14_stop_queue_freeze import _ask
from agent_py_agent.tests.test_s1_stop_obligation_self_heal import _Clock
from agent_py_agent.tests.test_s5_1_status_active_index import _drain
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
    _obligations,
    _receipt_path,
    _request,
    _settled,
    _stop,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import gateway as gateway


@pytest.fixture(autouse=True)
def _retire_test_sqlite_connections():
    yield
    sqlite_pool.retire_idle_connections(now=float("inf"))

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows guard
    fcntl = None


@pytest.fixture(autouse=True)
def _private_gateway_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "r5-f01-home"))


def _hold_independent_sidecar_flock(path):
    """用独立 FD 对原请求 .lock 侧车文件持有真实 OS flock，复现正常写者短锁竞争。"""
    assert fcntl is not None
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release_independent_flock(fd: int) -> None:
    assert fcntl is not None
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@pytest.mark.parametrize("lock_mode", ["thread_transition", "independent_sidecar_flock"])
def test_lock_busy_inbox_original_is_frozen_and_delivered_once_after_release(gateway, lock_mode):
    """未绑定线程的首条入站消息在写锁短暂占用时仍按原代冻结，释放锁后同一 operation 仅取消原代一次。"""
    if lock_mode == "independent_sidecar_flock" and fcntl is None:
        pytest.skip("POSIX fcntl required")
    agent, paths, _ = gateway
    original = _ask(gateway, "f01-locked-inbox-original")
    before_bytes = original.read_bytes()
    receipt = read_gateway_input_receipt(paths, original.stem, snapshot_only=True)
    assert receipt is not None and receipt.state == "queued"

    message_id = f"stop-f01-{lock_mode}"
    if lock_mode == "independent_sidecar_flock":
        fd = _hold_independent_sidecar_flock(original)
        try:
            assert io.read_json_file_report(original, blocking=False).lock_busy
            started = time.monotonic()
            code, first = _stop(gateway, message_id)
            elapsed = time.monotonic() - started
            assert elapsed < 3.0, f"发现/冻结在锁忙下阻塞过久: {elapsed:.2f}s"
            assert code in {200, 202}, first
            op = first["operation_id"]
            stored = read_json_file(_receipt_path(gateway, op))
            manifest = stored["stop_manifest"]
            assert manifest["complete"] is True
            assert manifest["candidates"]["requests"] == [original.stem]
            assert manifest["stop_requests"] == [original.stem]
            assert manifest["stop_request_generations"][original.stem] == ["", 0, "", ""]
            assert manifest["pending_first_delivery"] is True
            assert stored["state"] == "prepared"
            assert first["delivery_status"] == "unknown"
            assert original.read_bytes() == before_bytes
            assert not io.read_json_snapshot(original, trusted_root=paths.root).payload.get("cancel_requested")
        finally:
            _release_independent_flock(fd)
    else:
        held, release = Event(), Event()

        def hold_writer():
            with locked_file_transition(original):
                held.set()
                assert release.wait(10)

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(hold_writer)
            try:
                assert held.wait(5)
                assert io.read_json_file_report(original, blocking=False).lock_busy
                started = time.monotonic()
                code, first = _stop(gateway, message_id)
                elapsed = time.monotonic() - started
                assert elapsed < 3.0, f"发现/冻结在锁忙下阻塞过久: {elapsed:.2f}s"
                assert code in {200, 202}, first
                op = first["operation_id"]
                stored = read_json_file(_receipt_path(gateway, op))
                manifest = stored["stop_manifest"]
                assert manifest["complete"] is True
                assert manifest["candidates"]["requests"] == [original.stem]
                assert manifest["stop_requests"] == [original.stem]
                assert manifest["stop_request_generations"][original.stem] == ["", 0, "", ""]
                assert manifest["pending_first_delivery"] is True
                assert stored["state"] == "prepared"
                assert original.read_bytes() == before_bytes
            finally:
                release.set()
            worker.result(timeout=5)

    # 释放锁后，同 operation 重驱只向原代投递取消一次并收口 4/4 证明。
    later_other = _ask(gateway, "f01-unrelated-other-session", conversation="c-other")
    later_other_bytes = later_other.read_bytes()
    code, done = _stop(gateway, message_id)
    assert code == 200 and done["operation_id"] == op, done
    assert done["control_state"] == "completed"
    assert done["delivery_status"] == "accepted"
    assert done["details"]["convergence"]["proofs"] == _ALL_PROVEN
    assert _settled(gateway, original)
    assert later_other.read_bytes() == later_other_bytes
    assert not read_json_file(later_other).get("cancel_requested")
    # 二次重放幂等，不再重复改写原件或触碰其他请求。
    receipt_bytes = _receipt_path(gateway, op).read_bytes()
    code, replay = _stop(gateway, message_id)
    assert code == 200 and replay["operation_id"] == op and replay["control_state"] == "completed"
    assert _receipt_path(gateway, op).read_bytes() == receipt_bytes
    assert later_other.read_bytes() == later_other_bytes


def test_lock_busy_with_active_index_and_unrelated_owner_lock(case):
    """热 SQLite 活动索引完整时，本 owner 锁忙不漏冻结且其他 owner 持锁不阻塞也不被取消。"""
    if fcntl is None:
        pytest.skip("POSIX fcntl required")
    paths = case.server.paths
    scope_id = "f01-shared-conv"

    def send(actor, route, body):
        return post(
            case,
            {"conversation_id": scope_id, **body},
            actor=actor,
            path=route,
            timeout=10,
            headers=(("X-Conversation-Id", scope_id),),
        )

    def ask(actor, label):
        code, body = send(actor, "/ask", {"goal": label, "delivery_intent": "queue", "metadata": {"message_id": label}})
        assert code == 202, body
        return paths.inbox / f"{body['request_id']}.json"

    alice_req = ask("alice", "alice-queued")
    bob_req = ask("bob", "bob-queued")
    bob_before = bob_req.read_bytes()
    _drain(paths)

    alice_owner = OwnerIdentity.provider_user("local", "alice")
    scope = control_service.GatewayControlScope("alice", "local", scope_id, resolved_owner=alice_owner)
    shards = (*request_active_index.status_scope_shards(scope), "unreadable:", "corrupt:")
    idx = request_active_index.read_active_shards(paths.inbox, shards, limit=64)
    assert not idx.gap and idx.names == (alice_req.name,), idx

    # Bob 持续持锁期间，Alice 自己短暂持锁发现，释放 Alice 锁后 Alice 完成且 Bob 零受影响。
    bob_fd = _hold_independent_sidecar_flock(bob_req)
    try:
        alice_fd = _hold_independent_sidecar_flock(alice_req)
        try:
            records, complete, pending = control_service._stop_queue_report(paths, scope, 64)
            assert complete is True
            assert pending is None
            assert [r.payload["id"] for r in records] == [alice_req.stem]
            code, first = send("alice", "/client/turn-stop", {"message_id": "alice-stop-f01"})
            assert code in {200, 202}, first
            op = first["operation_id"]
            gw = (case.server.agent, paths, case.server)
            manifest = read_json_file(_receipt_path(gw, op))["stop_manifest"]
            assert manifest["complete"] is True
            assert manifest["candidates"]["requests"] == [alice_req.stem]
            assert manifest["stop_requests"] == [alice_req.stem]
            assert manifest["pending_first_delivery"] is True
        finally:
            _release_independent_flock(alice_fd)

        code, done = send("alice", "/client/turn-stop", {"message_id": "alice-stop-f01"})
        assert code == 200 and done["operation_id"] == op, done
        assert done["control_state"] == "completed"
        assert done["details"]["convergence"]["proofs"] == _ALL_PROVEN
        assert _settled(gw, alice_req)
        assert bob_req.read_bytes() == bob_before
        assert not io.read_json_snapshot(bob_req, trusted_root=paths.root).payload.get("cancel_requested")
    finally:
        _release_independent_flock(bob_fd)


@pytest.mark.parametrize("new_conversation", ["other", "original"])
@pytest.mark.parametrize("publication_pending", [False, True])
def test_stop_coverage_checks_new_names_without_expanding_frozen_scope(
    case, monkeypatch, new_conversation, publication_pending,
):
    paths = case.server.paths

    def send(conversation_id, path, body):
        return post(case, {"conversation_id": conversation_id, **body}, path=path,
                    headers=(("X-Conversation-Id", conversation_id),), timeout=10)

    def ask(conversation_id, message_id):
        code, body = send(conversation_id, "/ask", {
            "goal": message_id, "message_id": message_id, "delivery_intent": "queue",
        })
        assert code == 202, body
        return paths.inbox / f"{body['request_id']}.json"

    target = ask("original", "first-target")
    _drain(paths)
    read_frontiers = request_active_index.read_active_frontiers
    admitted = []

    def add_after_selection(inbox, shards):
        if not admitted:
            before = read_frontiers(inbox, shards)
            with monkeypatch.context() as patch:
                if publication_pending:
                    def lose_confirmation(*_args):
                        raise OSError("canonical committed but active confirmation deferred")

                    patch.setattr(request_ready_index, "resolve_active_intent", lose_confirmation)
                    patch.setattr(request_ready_index, "wake_active_index", lambda _inbox: None)
                admitted.append(ask(new_conversation, "new-request"))
            assert read_frontiers(inbox, shards) != before
            if publication_pending:
                pending = request_active_index.read_active_shards(inbox, shards, limit=64)
                assert pending.gap == "STATUS_ACTIVE_INDEX_FRONTIER_GAP"
        return read_frontiers(inbox, shards)

    monkeypatch.setattr(request_active_index, "read_active_frontiers", add_after_selection)
    _, receipt = send("original", "/client/turn-stop", {"message_id": "stop-frozen-original"})
    gw = (case.server.agent, paths, case.server)
    manifest = read_json_file(_receipt_path(gw, receipt["operation_id"]))["stop_manifest"]
    assert manifest["candidates"]["requests"] == [target.stem]
    assert not read_json_file(admitted[0]).get("cancel_requested")
    assert _settled(gw, target)
    if new_conversation == "original":
        assert not manifest["complete"]
        assert receipt["control_state"] != "completed"
    else:
        assert manifest["complete"]
        assert receipt["control_state"] == "completed"
        assert receipt["details"]["convergence"]["proofs"] == _ALL_PROVEN


@pytest.mark.parametrize("outcome", ["advance", "expired", "empty"])
def test_pending_queue_coverage_retains_original_watermark_until_late_review(gateway, monkeypatch, outcome):
    agent, paths, _server = gateway
    clock = _Clock()
    monkeypatch.setattr(stop_convergence, "time", clock)
    monkeypatch.setattr(operations, "time", clock)
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    original_path = _ask(gateway, "original-with-pending-coverage",
                         conversation="c-other" if outcome == "empty" else "c-1")
    _drain(paths)
    verify = control_service.verify_frozen_stop_queue_coverage
    waiting = Event()
    waiting.set()
    monkeypatch.setattr(control_service, "verify_frozen_stop_queue_coverage",
                        lambda *args: None if waiting.is_set() else verify(*args))
    message_id = "pending-queue-watermark"
    code, first = _stop(gateway, message_id)
    assert code == 202 and first["delivery_status"] == "unknown", first
    op = first["operation_id"]
    path = _receipt_path(gateway, op)
    frozen = read_json_file(path)["stop_manifest"]
    witness = frozen["pending_queue_coverage"]
    assert witness["generation"] and witness["frontiers"] and witness["names"] == [original_path.name]
    assert _obligations(gateway) == [op]

    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    clock.now += 3
    operations.drain_stop_obligations(agent, paths)
    _, pending = _request(gateway, "GET", f"/control-status/{op}")
    convergence = pending["details"]["convergence"]
    assert convergence["manifest_complete"] is False and not any(convergence["proofs"].values())
    assert _settled(gateway, original_path) is (outcome != "empty")

    clock.now = frozen["stop_started_at"] + stop_convergence.STOP_CONVERGENCE_DEADLINE_SECONDS + 1
    operations.drain_stop_obligations(agent, paths)
    interim = read_json_file(path)
    assert interim["state"] == "physical_exit_unconfirmed" and _obligations(gateway) == [op]
    assert interim["stop_manifest"]["pending_queue_coverage"] == witness
    assert interim["result"]["delivery_status"] == "unknown"

    other_path = _ask(gateway, "later-other-session", conversation="c-other")
    other_before = other_path.read_bytes()
    clock.now += 3
    if outcome == "expired":
        clock.now = frozen["stop_started_at"] + frozen["late_proof_window_seconds"] + 1
    waiting.clear()
    operations.drain_stop_obligations(agent, paths)
    final = read_json_file(path)
    assert not _obligations(gateway) and "pending_queue_coverage" not in final["stop_manifest"]
    assert final["stop_manifest"]["candidates"] == frozen["candidates"]
    assert other_path.read_bytes() == other_before
    if outcome != "advance":
        assert final["state"] == "physical_exit_unconfirmed"
        reason = "window_expired" if outcome == "expired" else "original_targets_unproven"
        assert final["stop_manifest"]["fence_errors"]["queue_coverage"] == reason
        assert final["result"]["delivery_status"] == "unknown"
    else:
        assert final["state"] == "completed" and final["result"]["delivery_status"] == "accepted"
        assert final["result"]["details"]["convergence"]["proofs"] == _ALL_PROVEN
        assert final["result"]["details"]["convergence"]["late_proof_at"] == clock.now


@pytest.mark.parametrize("ready_schema_was_created", [False, True])
def test_first_native_admission_certifies_empty_index_without_maintenance(gateway, ready_schema_was_created):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
        private_projection_connection,
    )
    from agent_py_agent.agent.gateway_parts.request_ready_schema import ready_index_database

    _, paths, _ = gateway
    if ready_schema_was_created:
        with private_projection_connection(ready_index_database(paths.inbox)) as db:
            request_active_index.adopt_active_requests(db, ())
    original = _ask(gateway, "first-native-request")
    scope = control_service.GatewayControlScope("u-1", "feishu", "c-1", resolved_owner=OwnerIdentity.local_main())
    shards = request_active_index.status_scope_shards(scope)
    view = request_active_index.read_active_shards(paths.inbox, shards, limit=8, include_pending=True)
    assert not view.gap and view.generation and view.names == (original.name,), view


@pytest.mark.slow
def test_eighty_concurrent_http_stops_each_prove_original_queued_request(tmp_path, monkeypatch):
    home = tmp_path / "eighty-sessions"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    count = 80
    config = AgentConfig(my_agent_home=str(home), model_backend="echo", enable_plugins=False,
                         enable_self_learning=False, enable_subagents=False, gateway_per_user_owner_scoping=False,
                         gateway_http_max_outstanding_requests=256, gateway_http_max_request_workers=128,
                         gateway_inbox_owner_pending_limit=128, gateway_inbox_global_pending_limit=256)
    agent = SimpleAgent(config, tmp_path / "workspace")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=authenticated_middleware(home),
    ))
    ready_to_stop, shutdown = Event(), Event()

    def send(conversation, endpoint, body, *, method="POST"):
        return _post(server, agent, endpoint, body, conversation=conversation, method=method)

    def admit(index):
        conversation = f"stop-scope-{index}"
        code, result = send(conversation, "/ask", {"prompt": "queued only", "conversation_id": conversation,
                                                   "metadata": {"message_id": f"q-{index}"}})
        assert code == 202, result
        return conversation, result["request_id"]

    def maintain():
        while not shutdown.is_set():
            delay = operations.drain_stop_obligations(agent, paths)
            shutdown.wait(0.1 if delay is None else max(0.04, min(0.5, delay)))

    def stop(original):
        conversation, request_id = original
        assert ready_to_stop.wait(20)
        deadline, operation_id = time.monotonic() + 85, ""
        body = {"conversation_id": conversation, "message_id": f"stop-{request_id}", "scope": "thread"}
        while time.monotonic() < deadline:
            if operation_id:
                code, result = send(conversation, f"/control-status/{operation_id}", None, method="GET")
            else:
                code, result = send(conversation, "/client/turn-stop", body)
                operation_id = result.get("operation_id", "")
            assert code in {200, 202, 503}, (conversation, code, result)
            if result.get("control_state") == "completed":
                proof = result["details"]["convergence"]
                assert result["operation_id"] == operation_id and result["delivery_status"] == "accepted"
                assert proof["manifest_complete"] and proof["proofs"] == _ALL_PROVEN
                return operation_id
            shutdown.wait(0.25)
        pytest.fail(f"{conversation}/{request_id} has no complete receipt: {code} {result}")

    with kept_files.writable_process_scope(True):
        try:
            server.start()
            with ThreadPoolExecutor(8) as admission:
                originals = list(admission.map(admit, range(count)))
            # 停机到来前没有状态读或人工预热。所有原候选由真实 HTTP 接单的写前登记覆盖。
            with ThreadPoolExecutor(count + 1) as workers:
                maintenance = workers.submit(maintain)
                stops = [workers.submit(stop, original) for original in originals]
                ready_to_stop.set()
                try:
                    operation_ids = [future.result() for future in stops]
                finally:
                    shutdown.set()
                maintenance.result()
            assert len(set(operation_ids)) == count
            for (_, request_id), operation_id in zip(originals, operation_ids, strict=True):
                receipt = operations.read_gateway_control_operation(paths, operation_id)
                assert receipt.stop_manifest["candidates"]["requests"] == [request_id]
                assert receipt.stop_manifest["acted"]["requests"] == [request_id]
                assert _settled((agent, paths, server), paths.inbox / f"{request_id}.json")
            assert _obligations((agent, paths, server)) == []
            assert not list(paths.inbox.glob("*.json")) and not list(paths.processing.glob("*.json"))
        finally:
            server.stop()


@pytest.mark.parametrize("shape", ["fresh", "resumed", "legacy"])
def test_published_queue_stop_fence_prevents_claim_before_control_delivery(gateway, monkeypatch, shape):
    from agent_py_agent.agent.gateway_parts import queue_service
    from agent_py_agent.agent.gateway_parts.recovery import requeue_current_processing_request
    from agent_py_agent.agent.gateway_parts.request_binding import (
        GatewayActiveTurnTransition,
        GatewayTaskBindingWriter,
    )
    from agent_py_agent.tests.test_stop_convergence_state_machine import _queued, _thread

    agent, paths, _ = gateway
    original = (_queued(gateway, _thread(gateway), "queued-before-fence-legacy") if shape == "legacy"
                else _ask(gateway, "queued-before-fence"))
    retained_claim = shape == "resumed"
    if retained_claim:
        claimed = claim_request(paths, original)
        assert claimed is not None and claimed.lease_epoch == 1
        thread = _thread(gateway)
        writer = GatewayTaskBindingWriter(claimed.path, original.stem, execution_attempt_id=claimed.execution_attempt_id)
        assert writer.bind_conversation_claim(thread.thread_id)
        transition = GatewayActiveTurnTransition(claimed.path, original.stem, claimed.execution_attempt_id)
        assert requeue_current_processing_request(
            paths, claimed, transition, preserve_priority=True, deferred_reason="GATEWAY_HISTORY_INDEX_PENDING",
            conversation_store=agent.conversation_store,
            history_preparation={"thread_id": thread.thread_id, "owner_id": agent.home_paths.owner_id},
        )
        pending = read_json_file(original)
        assert pending.get("conversation_claim") and not pending.get("execution_attempt_id")
        monkeypatch.setattr(queue_service, "_claim_wall_now", lambda: pending["not_before_at"] + 1)

    fence_published, release_control = Event(), Event()
    publish = stop_convergence.publish_stop_manifest
    observed = []

    def pause(agent, paths, scope, manifest, stop_id, **kwargs):
        frozen = publish(agent, paths, scope, manifest, stop_id, **kwargs)
        stored = read_json_file(_receipt_path(gateway, stop_id))
        assert stored["state"] == "prepared"
        assert stored["stop_manifest"]["stop_requests"] == [original.stem]
        assert read_json_file(original)["tool_stop_fence"] == stop_id
        observed.append(stop_id)
        fence_published.set()
        assert release_control.wait(6)
        return frozen

    monkeypatch.setattr(stop_convergence, "publish_stop_manifest", pause)
    with ThreadPoolExecutor(1) as worker:
        operation = worker.submit(_stop, gateway, "stop-before-dispatch-claim")
        try:
            assert fence_published.wait(6)
            assert claim_request(paths, original) is None
            assert not (paths.processing / original.name).exists()
            assert not (paths.terminal / original.name).exists()
            pending = read_json_file(original)
            assert pending["cancel_requested"] is True and pending["turn_phase"] == "closing"
            assert pending.get("lease_epoch", 0) == int(retained_claim)
            if retained_claim:
                assert pending.get("conversation_claim")
        finally:
            release_control.set()
        code, final = operation.result(timeout=10)
    assert code == 200 and final["operation_id"] == observed[0], final
    assert final["control_state"] == "completed"
    assert final["ok"] and final["delivery_status"] == "accepted"
    assert final["details"]["queued_cancelled"] == 1
    assert final["details"]["convergence"]["proofs"] == _ALL_PROVEN
    assert _settled(gateway, original)
    terminal = read_json_file(paths.terminal / original.name)
    assert terminal["tool_stop_fence"] == observed[0]
    assert terminal.get("lease_epoch", 0) == int(retained_claim)
    assert not terminal.get("execution_attempt_id")


def test_unfenced_queued_cancel_still_settles_in_claim_lane(gateway):
    from agent_py_agent.agent.gateway_parts.queue_service import mark_request_stopping_payload

    _, paths, _ = gateway
    original = _ask(gateway, "queued-cancel-unfenced")
    pending = mark_request_stopping_payload(read_json_file(original), user_id="u-1", now=time.time())
    write_json_file_atomic(original, pending)
    assert claim_request(paths, original) is None
    assert _settled(gateway, original)


@pytest.mark.parametrize("claimed_before_freeze,reclaimed,with_pty", [
    (False, False, False), (False, True, False),
    pytest.param(True, False, False, id="frozen-first-transport"),
    pytest.param(True, True, False, id="frozen-first-transport-reclaimed"),
    pytest.param(False, False, "normal", marks=pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")),
    pytest.param(False, False, "retry-consumer", marks=pytest.mark.skipif(os.name == "nt", reason="stdlib PTY requires POSIX")),
])
def test_frozen_unbound_request_stops_only_its_first_live_lease(
    gateway, monkeypatch, claimed_before_freeze, reclaimed, with_pty, request, tmp_path, _unsandboxed_spawn,
):
    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
    from agent_py_agent.agent.runtime_errors import DataCorruptionError
    from agent_py_agent.tests.test_stop_convergence_state_machine import _thread

    agent, paths, _ = gateway
    original = _ask(gateway, "queued-before-first-claim")
    first_claim = claim_request(paths, original) if claimed_before_freeze else None
    if claimed_before_freeze:
        assert first_claim is not None and first_claim.lease_epoch == 1
    generation = [first_claim.execution_attempt_id, 1, "", ""] if first_claim else ["", 0, "", ""]
    ready, bound = Event(), Event()
    stop_pty, release_pty = Event(), Event()
    freeze = stop_convergence.freeze_stop_manifest

    def pause(*args, **kwargs):
        draft = freeze(*args, **kwargs)
        assert draft["thread_ids"] == []
        assert draft["stop_request_generations"] == {original.stem: generation}
        ready.set()
        assert bound.wait(10)
        return draft

    monkeypatch.setattr(stop_convergence, "freeze_stop_manifest", pause)
    with ThreadPoolExecutor(1) as worker:
        operation = worker.submit(_request, gateway, "POST", "/client/turn-stop", {
            "scope": "session", "message_id": "stop-while-unbound",
        })
        try:
            assert ready.wait(6)
            current = first_claim or claim_request(paths, original)
            assert current is not None and current.lease_epoch == 1
            if reclaimed:
                resume = ProviderTransientResume(
                    0, "PROVIDER_RETRY_BLOCKED", agent.conversation_store, not_before_at=time.time(),
                    expected_execution_attempt_id=current.execution_attempt_id,
                    expected_lease_epoch=current.lease_epoch, admission_deferred=True,
                )
                assert requeue_provider_transient_processing(paths, current.path, current.request_id, resume)
                current = claim_request(paths, original)
                assert current is not None and current.lease_epoch == 2
            thread = _thread(gateway)
            writer = GatewayTaskBindingWriter(current.path, original.stem, execution_attempt_id=current.execution_attempt_id)
            assert writer.bind_conversation_claim(thread.thread_id)
            claim = agent.conversation_store.claims.acquire({
                "thread_id": thread.thread_id, "task_id": f"gateway:{original.stem}", "reason": "gateway_foreground_turn",
            })
            repo = agent.subagents.runtime_db
            run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=original.stem,
                                           run_id=original.stem, thread_id=thread.thread_id, role="main")
            assert writer.bind_runtime_authority({"invocation_run_id": original.stem, "task_id": original.stem,
                                                  "run_id": original.stem, "agent_run_id": run["agent_run_id"],
                                                  "attempt_id": run["attempt_id"]})
            if with_pty:
                registry = pty.pty_session_registry
                pty_scope = {"owner_home": str(agent.home_paths.owner_home_dir), "session_id": thread.thread_id,
                             "root_task_id": original.stem, "run_id": original.stem, "attempt_id": run["attempt_id"]}
                original_pty = registry.start(_long_command(), tmp_path, run_scope=pty_scope)
                request.addfinalizer(lambda: registry.close(original_pty.session_id))
                neighbor_pty = registry.start(_long_command(), tmp_path,
                                              run_scope={**pty_scope, "attempt_id": "other-attempt"})
                retire = pty._retire_session_process

                def hold_close(process):
                    if process is original_pty.process:
                        stop_pty.set()
                        assert release_pty.wait(20)
                    return retire(process)

                monkeypatch.setattr(pty, "_retire_session_process", hold_close)
                request.addfinalizer(lambda: registry.close(neighbor_pty.session_id))
                request.addfinalizer(release_pty.set)
                if with_pty == "retry-consumer":
                    hold_refs = operations._hold_stop_pty_refs
                    registry_busy = Event()

                    def fault_hold(paths, operation_id, manifest):
                        if manifest.get("activated_first_claims") and not registry_busy.is_set():
                            registry_busy.set()
                            assert read_json_file(_receipt_path(gateway, operation_id))["stop_manifest"] == manifest
                            raise OSError(errno.EIO, "首次持久化后退出证明消费者登记被中断")
                        hold_refs(paths, operation_id, manifest)

                    monkeypatch.setattr(operations, "_hold_stop_pty_refs", fault_hold)
            before = current.path.read_bytes()
        finally:
            bound.set()
        code, response = operation.result(timeout=10)
    assert code in (200, 202), response
    op = response["operation_id"]
    receipt = _receipt_path(gateway, op)
    stored = read_json_file(receipt)
    assert stored["stop_manifest"]["thread_ids"] == []
    if reclaimed:
        operations.drain_stop_obligations(agent, paths)
        assert current.path.read_bytes() == before and repo.get_attempt(run["attempt_id"])["status"] == "running"
        assert read_json_file(receipt)["result"]["delivery_status"] == "unknown"
        return

    deadline = time.monotonic() + 8
    while not read_json_file(current.path).get("cancel_requested") and time.monotonic() < deadline:
        delay = operations.drain_stop_obligations(agent, paths)
        if delay:
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
    assert read_json_file(current.path)["cancel_requested"]
    assert repo.get_attempt(run["attempt_id"])["status"] == "cancelled"
    stored = read_json_file(receipt)
    activated = stored["stop_manifest"]["activated_first_claims"]
    assert activated[original.stem][:5] == [
        thread.thread_id, current.execution_attempt_id, claim["claim_id"], run["agent_run_id"], run["attempt_id"],
    ]
    assert not stored["result"]["details"]["convergence"]["proofs"]["physical_exit"]
    request_worker._finish_claimed_gateway_request(
        paths, current.path, current.request_id, {"id": current.request_id, "status": "interrupted", "ok": False},
        conversation_store=agent.conversation_store, execution_agent=agent,
        expected_execution_attempt_id=current.execution_attempt_id, expected_lease_epoch=current.lease_epoch,
    )
    agent.conversation_store.claims.finish({
        "thread_id": thread.thread_id, "claim_id": claim["claim_id"], "status": "cancelled",
    })
    if with_pty:
        assert stop_pty.wait(5) and original_pty.process.poll() is None
        _, pending = _request(gateway, "POST", "/client/turn-stop", {"scope": "session", "message_id": "stop-while-unbound"})
        assert pending["control_state"] != "completed", pending
        assert not pending["details"]["convergence"]["proofs"]["physical_exit"]
        ref, = read_json_file(receipt)["stop_manifest"]["pty_refs"]
        assert (ref["session_id"], ref["pid"]) == (original_pty.session_id, original_pty.process.pid)
        assert neighbor_pty.process.poll() is None
        release_pty.set()
        original_pty.process.wait(timeout=5)
        original_pty.retirement_future.result(timeout=5)
        assert read_json_file(receipt)["stop_manifest"]["pty_exited"] == [original_pty.session_id]
    _, final = _request(gateway, "POST", "/client/turn-stop", {"scope": "session", "message_id": "stop-while-unbound"})
    assert final["operation_id"] == op and final["control_state"] == "completed", final
    assert final["details"]["convergence"]["proofs"] == _ALL_PROVEN
    manifest = read_json_file(receipt)["stop_manifest"]
    assert manifest["thread_ids"] == [] and manifest["candidates"]["roots"] == []
    assert manifest["candidates"]["requests"] == manifest["acted"]["requests"] == [original.stem]
    assert manifest["stop_request_generations"] == {original.stem: generation}
    if claimed_before_freeze:
        replaced = {**manifest, "stop_request_generations": {original.stem: ["different-transport", 1, "", ""]}}
        with pytest.raises(DataCorruptionError, match="gateway stop first live claim is invalid"):
            stop_convergence.validate_stop_manifest(replaced)
    if with_pty:
        assert manifest["pty_exited"] == [original_pty.session_id]
        assert neighbor_pty.process.poll() is None


@pytest.mark.parametrize("already_bound", [False, True])
def test_stop_fence_distinguishes_before_dispatch_from_bound_runtime(gateway, monkeypatch, already_bound):
    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
    from agent_py_agent.tests.test_stop_convergence_state_machine import _thread

    agent, paths, _ = gateway
    request = _ask(gateway, "stops-on-runtime-binding")
    current = claim_request(paths, request)
    assert current is not None and current.lease_epoch == 1
    thread = _thread(gateway)
    writer = GatewayTaskBindingWriter(current.path, request.stem, execution_attempt_id=current.execution_attempt_id)
    assert writer.bind_conversation_claim(thread.thread_id)
    claim = agent.conversation_store.claims.acquire({
        "thread_id": thread.thread_id, "task_id": f"gateway:{request.stem}", "reason": "gateway_foreground_turn",
    })
    repo = agent.subagents.runtime_db
    binding = {"invocation_run_id": request.stem, "task_id": request.stem, "run_id": request.stem,
               "agent_run_id": "unpublished-run", "attempt_id": "unpublished-attempt"}
    if already_bound:
        run = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=request.stem,
                                       run_id=request.stem, thread_id=thread.thread_id, role="main")
        binding.update(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"])
        assert writer.bind_runtime_authority(binding)

    published, denied = Event(), Event()
    live_outcomes = []
    publish = stop_convergence.publish_stop_manifest
    stop_live = control_service._stop_live_window_request

    def observe_live_request(*args, **kwargs):
        result = stop_live(*args, **kwargs)
        live_outcomes.append(result)
        return result

    def pause(*args, **kwargs):
        manifest = publish(*args, **kwargs)
        assert manifest["stop_requests"] == [request.stem]
        assert read_json_file(current.path)["tool_stop_fence"]
        published.set()
        assert denied.wait(6)
        return manifest

    monkeypatch.setattr(stop_convergence, "publish_stop_manifest", pause)
    monkeypatch.setattr(control_service, "_stop_live_window_request", observe_live_request)
    body = {"scope": "session", "message_id": "runtime-binding-stop"}
    with ThreadPoolExecutor(1) as worker:
        stopping = worker.submit(_request, gateway, "POST", "/client/turn-stop", body)
        try:
            assert published.wait(6)
            if not already_bound:
                with pytest.raises(InterruptedError, match="尚未进入模型或工具"):
                    writer.bind_runtime_authority(binding)
                assert "runtime_authority" not in read_json_file(current.path)
        finally:
            denied.set()
        code, initial = stopping.result(timeout=10)
    assert code in (200, 202), initial
    assert live_outcomes and live_outcomes[0].ok, live_outcomes
    operation = initial["operation_id"]
    assert not read_json_file(_receipt_path(gateway, operation))["stop_manifest"].get("acted_partial")
    assert initial["delivery_status"] == "accepted"
    assert not initial["details"]["convergence"]["proofs"]["physical_exit"]
    if already_bound:
        assert repo.get_attempt(binding["attempt_id"])["status"] == "cancelled"
    request_worker._finish_claimed_gateway_request(
        paths, current.path, current.request_id, {"id": current.request_id, "status": "interrupted", "ok": False},
        conversation_store=agent.conversation_store, execution_agent=agent,
        expected_execution_attempt_id=current.execution_attempt_id, expected_lease_epoch=current.lease_epoch,
    )
    agent.conversation_store.claims.finish({
        "thread_id": thread.thread_id, "claim_id": claim["claim_id"], "status": "cancelled",
    })
    _, final = _request(gateway, "POST", "/client/turn-stop", body)
    assert final["operation_id"] == operation and final["control_state"] == "completed", final
    assert final["details"]["convergence"]["proofs"] == _ALL_PROVEN


def test_generation_changed_after_snapshot_discovery_protects_successor(gateway):
    """快照发现冻结原代后若原请求被重领换代，同 operation 释放锁重驱必须拒绝取消后继代。"""
    if fcntl is None:
        pytest.skip("POSIX fcntl required")
    agent, paths, _ = gateway
    original = _ask(gateway, "f01-gen-change")
    message_id = "stop-f01-gen-change"

    fd = _hold_independent_sidecar_flock(original)
    try:
        code, first = _stop(gateway, message_id)
        assert code in {200, 202}, first
        op = first["operation_id"]
        stored = read_json_file(_receipt_path(gateway, op))
        assert stored["state"] == "prepared"
        assert stored["stop_manifest"]["candidates"]["requests"] == [original.stem]
        assert stored["stop_manifest"]["stop_request_generations"][original.stem] == ["", 0, "", ""]
    finally:
        _release_independent_flock(fd)

    # 释放锁后原请求经历认领 -> 重排 -> 二次认领（新代次 lease_epoch=2）。
    first_claim = claim_request(paths, original)
    assert first_claim is not None and first_claim.lease_epoch == 1
    resume = ProviderTransientResume(
        0,
        "PROVIDER_RETRY_BLOCKED",
        agent.conversation_store,
        not_before_at=time.time(),
        expected_execution_attempt_id=first_claim.execution_attempt_id,
        expected_lease_epoch=first_claim.lease_epoch,
        admission_deferred=True,
    )
    assert requeue_provider_transient_processing(paths, first_claim.path, first_claim.request_id, resume)
    successor = claim_request(paths, paths.inbox / first_claim.path.name)
    assert successor is not None and successor.lease_epoch == 2
    assert successor.execution_attempt_id != first_claim.execution_attempt_id

    # 重驱原 operation：不能给后继写围栏或取消标记，且清单标为未确认。
    code, after = _stop(gateway, message_id)
    assert code in {200, 202} and after["operation_id"] == op, after
    current = read_json_file(successor.path)
    assert not current.get("tool_stop_fence")
    assert not current.get("cancel_requested")
    final_receipt = read_json_file(_receipt_path(gateway, op))
    assert final_receipt["state"] != "completed"
    assert final_receipt["stop_manifest"]["complete"] is False
    assert final_receipt["stop_manifest"]["fence_errors"].get("request_generation") == "original_generation_changed"


def test_corrupt_original_cannot_borrow_receipt_to_cancel(gateway):
    """原件真正损坏时即使入站回执完好也必须保留 unknown/gap，绝不借回执签发取消。"""
    agent, paths, _ = gateway
    original = _ask(gateway, "f01-corrupt-original")
    receipt = read_gateway_input_receipt(paths, original.stem, snapshot_only=True)
    assert receipt is not None and receipt.state == "queued"

    from agent_py_agent.agent.gateway_parts.request_owner_binding import frozen_request_owner

    # 直接损坏磁盘原件（非法 JSON），保留有效入站回执。
    corrupt_bytes = b'{"id": "broken'
    original.write_bytes(corrupt_bytes)

    owner = frozen_request_owner(receipt.prepared_request)
    scope = control_service.GatewayControlScope("u-1", "feishu", "c-1", resolved_owner=owner)
    record, certain = control_service._stop_queue_original(paths, original, scope)
    assert record is None and certain is False

    manifest = stop_convergence.freeze_stop_manifest(agent, paths, scope, prepare_fence=True)
    assert manifest["complete"] is False
    assert original.stem not in manifest["candidates"]["requests"]
    assert original.stem not in manifest["stop_requests"]
    assert original.read_bytes() == corrupt_bytes

    # 伪造错误 id（id != stem）同样不能借回执签发取消。
    write_json_file_atomic(
        original,
        {
            "id": "wrong-id",
            "kind": "ask",
            "status": "pending",
            "user_id": "u-1",
            "conversation": {"channel": "feishu", "channel_conversation_id": "c-1", "channel_user_id": "u-1"},
        },
    )
    record2, certain2 = control_service._stop_queue_original(paths, original, scope)
    assert record2 is None and certain2 is False


def test_moved_inbox_to_processing_with_lock_busy_freezes_first_claim(gateway):
    """原件在发现间隙从 inbox 移到 processing 且 processing 持锁时，快照仍能冻结首领原代。"""
    if fcntl is None:
        pytest.skip("POSIX fcntl required")
    from agent_py_agent.agent.gateway_parts.request_owner_binding import frozen_request_owner

    _, paths, _ = gateway
    original = _ask(gateway, "f01-moved-processing")
    receipt = read_gateway_input_receipt(paths, original.stem, snapshot_only=True)
    assert receipt is not None
    inbox_path = original
    claim = claim_request(paths, inbox_path)
    assert claim is not None and not inbox_path.exists() and claim.path.parent == paths.processing
    scope = control_service.GatewayControlScope(
        "u-1", "feishu", "c-1", resolved_owner=frozen_request_owner(receipt.prepared_request),
    )

    fd = _hold_independent_sidecar_flock(claim.path)
    try:
        assert io.read_json_file_report(claim.path, blocking=False).lock_busy
        record, certain = control_service._stop_queue_original(paths, inbox_path, scope)
        assert certain is True and record is not None
        assert record.path == claim.path
        assert record.payload["id"] == original.stem
        assert record.payload["lease_epoch"] == 1
    finally:
        _release_independent_flock(fd)
