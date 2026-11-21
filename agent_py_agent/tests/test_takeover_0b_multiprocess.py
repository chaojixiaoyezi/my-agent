"""用独立 W 进程验证 P3 会话归属、运输代次和物理执行槽的交错。"""
import multiprocessing
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import multiprocess_mode as mode
from agent_py_agent.agent.gateway_parts import queue_service, recovery, request_worker
from agent_py_agent.agent.gateway_parts.io import (
    _locked_json_path,
    gateway_turn_transition,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.multiprocess_admission import (
    reservation_file,
    session_scope_for_request,
    verify_claimable_reservation,
)
from agent_py_agent.agent.gateway_parts.multiprocess_bootstrap import freeze_worker_bootstrap
from agent_py_agent.agent.gateway_parts.multiprocess_route import WorkerPartition
from agent_py_agent.agent.gateway_parts.multiprocess_worker_dispatch import WorkerRequestPump
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_binding import GatewayActiveTurnTransition
from agent_py_agent.agent.gateway_parts.request_owner_binding import frozen_request_owner
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.test_gateway_durable_dispatch_scope import _gate
from agent_py_agent.tests.test_gateway_prepared_route_immutability import _fingerprint, _request
from agent_py_agent.tests.test_gateway_prepared_route_immutability import context as context


def _enqueue(paths, request_id, *, user="fixture-alice", conversation="shared", target=None):
    request = _request()
    request.update(id=request_id, request_id=request_id, user_id=user, status="pending")
    request["conversation"].update(channel="feishu", canonical_user_id=user, channel_conversation_id=conversation)
    request["metadata"].update(user_id=user, channel_message_id=request_id, client_input_digest=request_id)
    if target is not None:
        request["metadata"]["expected_turn_id"] = target
    _fingerprint(request)
    with delivery.gateway_input_transition(paths, request_id):
        receipt, _ = delivery.load_or_prepare_gateway_input_locked(
            paths, request_id=request_id, client_input_digest=request_id, client_message_id=request_id,
            guidance_dedupe_key=request_id, prepared_request=request,
        )
        delivery.queue_gateway_input_locked(paths, receipt)
    return paths.inbox / f"{request_id}.json"


def _admit(gate, path, *, snapshot=None):
    payload = read_json_file(path) if snapshot is None else snapshot
    return gate.admit(path, (frozen_request_owner(payload), session_scope_for_request(payload)),
                      request_worker.AdmissionLimits(8, 8), snapshot=payload)


def _receive(connection, *, timeout=45):
    assert connection.poll(timeout), "工作进程未返回预期阶段观察"
    return connection.recv()


@contextmanager
def _process(target, *args):
    spawn = multiprocessing.get_context("spawn")
    parent, child = spawn.Pipe()
    process = spawn.Process(target=target, args=(child, *args))
    process.start()
    child.close()
    try:
        yield parent, process.pid
        process.join(5)
        assert process.exitcode == 0
    finally:
        parent.close()
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()


def _worker_run(connection, gateway_root, owner_root, expected, behavior, due_offset):
    from agent_py_agent.agent.conversation.run_claim import ConversationLaneDeferred
    from agent_py_agent.agent.core import configure_canonical_background_contracts

    configure_canonical_background_contracts()
    paths = gateway_paths_from_root(gateway_root)
    queue_service.ensure_gateway_folders(paths)
    owner = OwnerIdentity(*expected["route"]["owner"])
    partition = WorkerPartition(expected["route"]["worker"], 2, expected["route"]["c_run_id"])
    mode._WORKER_PARTITION = partition
    frozen = freeze_worker_bootstrap(mode.WorkerLaunch(partition, paths.root, owner_root, os.getppid()))
    hp = home_paths_with_owner(home_paths(owner_root), resolve_owner_home(owner_root, owner))
    config = AgentConfig(my_agent_home=str(owner_root), my_agent_owner_provider=owner.provider,
                         my_agent_owner_kind=owner.owner_kind, my_agent_owner_id=owner.owner_id)
    agent = SimpleNamespace(home_paths=hp, root=owner_root.parent, conversation_store=None, config=config)
    pool = SimpleNamespace(get=lambda _: agent, pin=lambda _: nullcontext())

    # 独立子进程中推进墙钟，避免实际等待回队到期。
    system_time = time.time
    time.time = lambda: system_time() + due_offset
    request_worker.GATEWAY_LANE_DEFER_SECONDS = 120
    original_requeue = recovery.requeue_current_processing_request

    def requeue(*args, **kwargs):
        result = original_requeue(*args, **kwargs)
        connection.send(("requeued", result))
        if behavior == "hold_slot":
            assert _receive(connection, timeout=10) == "physical_exit"
        return result

    def provider(context):
        assert context.request_id == expected["id"]
        payload = context.request_payload
        transition = GatewayActiveTurnTransition(context.processing_path, context.request_id,
                                                  payload["execution_attempt_id"])
        transition("reserve", lambda: connection.send(("claimed", payload)))
        if behavior in {"requeue", "hold_slot"}:
            # 模拟车道在业务开始前拒绝，仍沿生产重排和 future 归还路径。
            raise ConversationLaneDeferred("claim_wait_timeout", holder_task_id=f"gateway:{context.request_id}")
        assert _receive(connection, timeout=10) == "commit_effect"
        connection.send(("effect", payload["execution_attempt_id"]))
        return {"id": context.request_id, "ok": True, "status": "done", "response": "合成效果"}

    recovery.requeue_current_processing_request = requeue
    request_worker._process_claimed_gateway_request = provider
    with connection:
        pump = WorkerRequestPump(frozen, pool, 1)
        try:
            assert pump.poll() == 1
        finally:
            pump.close()
        connection.send(("closed", pump.inflight))


def _assert_successor_waits(gate, successor, original):
    assert _admit(gate, successor) == {"status": "blocked", "reason": "conversation_busy"}
    assert successor.exists() and "route" not in read_json_file(successor)
    assert not reservation_file(gate.paths, successor.stem).exists()
    assert gate.occupied_snapshot()["lane_owners"] == {
        session_scope_for_request(original)["key_sha256"]: {original["id"]},
    }


@pytest.mark.parametrize("variant", ["ordinary", "restart_successor_first", "delayed_physical_exit"])
def test_cross_process_deferred_owner_keeps_lane_until_exact_terminal(context, monkeypatch, variant):
    gate, _ = _gate(context, monkeypatch)
    paths = gate.paths
    # B 文件名更早，模拟重启展开队列时优先观察后来者。
    original = _enqueue(paths, "z-original")
    successor = _enqueue(paths, "a-successor")
    admitted = _admit(gate, original)
    assert admitted["status"] == "admitted"
    stamped = admitted["request"]
    behavior = "hold_slot" if variant == "delayed_physical_exit" else "requeue"
    with _process(_worker_run, paths.root, context.home_root, stamped, behavior, 0) as (connection, initial_pid):
        event, first = _receive(connection)
        assert event == "claimed" and first["lease_epoch"] == 1
        assert _receive(connection) == ("requeued", True)
        if variant == "delayed_physical_exit":
            _assert_successor_waits(gate, successor, first)
            connection.send("physical_exit")
        assert _receive(connection) == ("closed", 0)
    assert gate.release_if_terminal(original.stem)["reason"] == "terminal_missing"
    if variant == "restart_successor_first":
        _assert_successor_waits(gate, successor, first)
    queued = read_json_file(original)
    assert queued["lease_epoch"] == 1 and "execution_attempt_id" not in queued
    assert _admit(gate, original, snapshot=stamped)["reason"] == "request_claim_changed"
    assert _admit(gate, original)["reservation"] == admitted["reservation"]
    with _process(_worker_run, paths.root, context.home_root, queued, "finish", 180) as (connection, resumed_pid):
        assert resumed_pid != initial_pid
        event, second = _receive(connection)
        assert event == "claimed" and second["lease_epoch"] == 2
        assert second["execution_attempt_id"] != first["execution_attempt_id"]
        _assert_successor_waits(gate, successor, second)
        assert verify_claimable_reservation(
            {**second, "conversation": {**second["conversation"], "channel_conversation_id": "other"}},
            admitted["reservation"],
        )["reason"] == "session_scope_mismatch"

        # 注入不确定的旧归档发布，当前热请求仍提供精确 CAS 证据。
        terminal_path = paths.terminal / original.name
        stale_response = {"id": original.stem, "ok": True, "status": "done", "response": "旧尝试"}
        stale_terminal = recovery._terminal_gateway_request_payload(original.stem, first, stale_response)
        write_json_file_atomic(terminal_path, stale_terminal)
        assert gate.release_if_terminal(original.stem) == {"released": False, "reason": "terminal_claim_conflict"}
        _assert_successor_waits(gate, successor, second)
        terminal_path.unlink()
        connection.send("commit_effect")
        assert _receive(connection) == ("effect", second["execution_attempt_id"])
        assert _receive(connection) == ("closed", 0)
    terminal = read_json_file(terminal_path)
    assert terminal["execution_attempt_id"] == second["execution_attempt_id"] and terminal["lease_epoch"] == 2
    write_json_file_atomic(terminal_path, {**terminal, "route": {**terminal["route"], "c_run_id": "stale-c"}})
    assert gate.release_if_terminal(original.stem) == {"released": False, "reason": "terminal_route_conflict"}
    _assert_successor_waits(gate, successor, second)
    write_json_file_atomic(terminal_path, terminal)
    assert gate.release_if_terminal(original.stem) == {"released": True}
    assert gate.release_if_terminal(original.stem)["reason"] == "already_released"
    assert _admit(gate, successor)["status"] == "admitted"
    with gateway_turn_transition(paths, successor.stem):
        cancelled = dict(read_json_file(successor), cancel_requested=True, turn_phase="closing",
                         cancel_requested_at=time.time())
        write_json_file_atomic(successor, cancelled)
        assert queue_service.settle_pending_stop_locked(paths, successor, cancelled)
    assert gate.release_if_terminal(successor.stem) == {"released": True}
    assert read_json_file(paths.terminal / successor.name)["status"] == "cancelled"
    assert gate.occupied_snapshot()["lane_owners"] == {}


def _hold_record(connection, path):
    with connection, _locked_json_path(path):
        connection.send("held")
        assert _receive(connection, timeout=10) == "release"


def test_locked_request_defers_while_another_owner_admits(context, monkeypatch):
    gate, _ = _gate(context, monkeypatch)
    busy = _enqueue(gate.paths, "busy")
    other = _enqueue(gate.paths, "unrelated", user="fixture-bob")
    snapshot = read_json_file(busy)
    with _process(_hold_record, busy) as (connection, _):
        assert _receive(connection) == "held"
        assert gate.try_close_unroutable_pending(busy, snapshot=snapshot)["reason"] == "request_busy"
        assert _admit(gate, busy, snapshot=snapshot)["reason"] == "request_busy"
        assert not reservation_file(gate.paths, busy.stem).exists()
        assert _admit(gate, other)["status"] == "admitted"
        connection.send("release")
    assert _admit(gate, busy)["status"] == "admitted"


def test_locked_steer_target_defers_without_holding_coordinator(context, monkeypatch):
    gate, _ = _gate(context, monkeypatch)
    paths = gate.paths
    target = _enqueue(paths, "target")
    steering = _enqueue(paths, "steering", target=target.stem)
    other = _enqueue(paths, "other", user="fixture-bob")
    with gateway_turn_transition(paths, target.stem):
        stopped = dict(read_json_file(target), cancel_requested=True, turn_phase="closing",
                       cancel_requested_at=time.time())
        write_json_file_atomic(target, stopped)
        assert queue_service.settle_pending_stop_locked(paths, target, stopped)
    with _process(_hold_record, paths.terminal / target.name) as (connection, _):
        assert _receive(connection) == "held"
        assert _admit(gate, steering)["reason"] == "target_turn_busy"
        assert steering.exists() and not reservation_file(paths, steering.stem).exists()
        assert _admit(gate, other)["status"] == "admitted"
        connection.send("release")
    result = _admit(gate, steering)
    assert result["status"] == "expired", result
    assert read_json_file(paths.terminal / steering.name)["terminal_response"]["error_code"] == "EXPIRED_TARGET_TURN"


@pytest.mark.parametrize("canonical_builder", [False, True], ids=["original-wire", "terminal-builder"])
def test_release_canonical_cancellation_while_pending_reader_holds_json_lock(context, monkeypatch, canonical_builder):
    gate, _ = _gate(context, monkeypatch)
    path = _enqueue(gate.paths, "history-cancelled")
    assert _admit(gate, path)["status"] == "admitted"
    pending = read_json_file(path)
    with gateway_turn_transition(gate.paths, path.stem):
        # 模拟已发表终态、尚未清理同代热副本的窗口。
        response = {"id": path.stem, "ok": False, "status": "cancelled", "response": ""}
        terminal = recovery._terminal_gateway_request_payload(path.stem, pending, response)
        if not canonical_builder:
            terminal.pop("lease_owner")
        write_json_file_atomic(gate.paths.terminal / path.name, terminal)
    acquired, release = Event(), Event()

    def read_pending():
        with _locked_json_path(path):
            acquired.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        reader = executor.submit(read_pending)
        try:
            assert acquired.wait(5)
            assert gate.release_if_terminal(path.stem) == {"released": True}
        finally:
            release.set()
        reader.result(timeout=5)

    assert read_json_file(reservation_file(gate.paths, path.stem))["state"] == "released"
    assert gate.release_if_terminal(path.stem)["reason"] == "already_released"
