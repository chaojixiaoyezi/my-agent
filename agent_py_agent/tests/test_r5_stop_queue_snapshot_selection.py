"""R5-F01 回归：/stop 队列发现用受信根无跟随原子快照读取，短锁不漏冻结目标且送达仍在执行锁内重验。"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agent_py_agent.agent.gateway_parts import (
    control_operation_service as operations,
)
from agent_py_agent.agent.gateway_parts import (
    control_service,
    io,
    request_active_index,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    read_gateway_input_receipt,
)
from agent_py_agent.agent.gateway_parts.io import (
    locked_file_transition,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.recovery import (
    ProviderTransientResume,
    requeue_provider_transient_processing,
)
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_gateway_client_history_healthy20 import case as case
from agent_py_agent.tests.test_gateway_client_history_healthy20 import post
from agent_py_agent.tests.test_r4_c14_stop_queue_freeze import _ask
from agent_py_agent.tests.test_s5_1_status_active_index import _drain
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    _ALL_PROVEN,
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
            records, complete = control_service._stop_queue_report(paths, scope, 64)
            assert complete is True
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
