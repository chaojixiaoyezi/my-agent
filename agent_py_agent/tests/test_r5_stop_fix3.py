"""停止车道：同一 owner 的耐久关权、单目标写前提示与本地 IO 预算。无 HTTP 服务、外部进程或模型。"""
from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import input_dependencies, named_work, task_resources
from agent_py_agent.agent.conversation.control_commands import (
    ConversationControlResult,
    parse_conversation_control,
)
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import (
    control_service,
    io,
    queue_service,
    recovery_pending_index,
)
from agent_py_agent.agent.gateway_parts import logging as gateway_logging
from agent_py_agent.agent.gateway_parts import stop_convergence as stops
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.tooling import process_resource_stop
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity


@pytest.fixture(params=["local", "feishu"])
def lane(request, tmp_path, monkeypatch):
    channel = request.param
    owner = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user(channel, "ou-synthetic")
    scope = control_service.GatewayControlScope(owner.owner_id, channel, "synthetic-room",
                                               {"message_id": "synthetic-stop"}, resolved_owner=owner)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in (paths.inbox, paths.terminal, paths.root / "control_operations"):
        folder.mkdir(mode=0o700, parents=True)
    clock = SimpleNamespace(now=time.time(), monotonic=time.monotonic, sleep=time.sleep)
    clock.time = lambda: clock.now
    monkeypatch.setattr(stops, "time", clock)
    monkeypatch.setattr(operations, "time", clock)
    monkeypatch.setattr(stops, "_INDEXES", {})
    monkeypatch.setattr(stops, "_WAKERS", {})
    return paths, scope, clock


def _manifest(clock, *, root="", request=""):
    ids = {"roots": [root] if root else [], "requests": [request] if request else [], "processes": [], "turns": []}
    return {"schema": stops.STOP_MANIFEST_SCHEMA, "complete": True, "stop_started_at": clock.now,
            "frozen_at": clock.now, "thread_ids": ["thread"], "candidates": ids,
            "acted": None if root else ids, "runner_refs": [], "stop_requests": ids["requests"],
            "stop_attempts": [["thread", "agent-run", "attempt"]] if root else [],
            "stop_request_generations": {key: ["", 0, "", ""] for key in ids["requests"]},
            "late_proof_window_seconds": 600}


def _busy(kind):
    if kind == "admission":
        return RuntimeDatabaseDeferred("control_fd_capacity", effect_outcome="not_started")
    error = sqlite3.OperationalError("synthetic busy")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


@pytest.mark.parametrize("kind", ["admission", "busy"])
@pytest.mark.parametrize("expiry", ["write", "delivery", "late"])
def test_original_close_is_durable_before_proofs_and_survives_expiry(lane, monkeypatch, kind, expiry):
    paths, scope, clock = lane
    link = SimpleNamespace(task_id="root", thread_id="thread", status="active", input_dependency_refs=())
    row = {"agent_run_id": "agent-run", "current_attempt_id": "attempt", "run_id": "run", "role": "main",
           "parent_agent_run_id": "", "task_run_id": "task-run"}
    calls, cancelled, checkpoints = [], [], []

    def update_status(change):
        assert link.status == change["expected_status"]
        saved = operations.read_gateway_control_operation(paths, operations.gateway_control_operation_id(scope))
        checkpoints.append(saved.stop_manifest.get("pending_authority_close"))
        link.status = change["status"]
        return link

    def settle(**change):
        assert link.status == "interrupted"
        calls.append((change["agent_run_id"], change["attempt_id"]))
        if len(calls) <= 2:
            if len(calls) == 1 and expiry == "write":
                budget.post_action_commit_deadline = time.monotonic() - 1
            raise _busy(kind)
        cancelled.append(change["status"])
        return {"settled": True}

    repo = SimpleNamespace(main_agent_run_for_task=lambda _: row, get_agent_run=lambda _: row,
                           get_attempt=lambda _: {"agent_run_id": "agent-run"}, get_task_run=lambda _: {"task_id": "root"},
                           settle_agent_run=settle)
    tasks = SimpleNamespace(transition_guard=nullcontext, load=lambda _: link, load_report=lambda _: (link, None),
                            update_status=update_status)
    goals = SimpleNamespace(transition_guard=nullcontext, load=lambda *a, **kw: None)
    agent = SimpleNamespace(subagents=SimpleNamespace(creation_guard=nullcontext, runtime_db=repo),
                            conversation_store=SimpleNamespace(tasks=tasks, goals=goals))
    active = control_service._GatewayRequestRecord(None, {
        "id": "root", "conversation_thread_id": "thread", "stop_runtime_authority": {
            "task_id": "root", "run_id": "run", "agent_run_id": "agent-run", "attempt_id": "attempt"}})

    def resolve(base, target):
        assert base is agent and target.resolved_owner == scope.resolved_owner
        return agent

    def deliver(base, _paths, _command, target):
        control_service._prepare_main_task_stop(resolve(base, target), active, "root", target)
        if expiry == "delivery":
            raise BlockingIOError("delivery budget")
        return ConversationControlResult("stop", False, "synthetic", delivery_status="unknown")

    # 单线程夹具只替换操作锁和底层 JSON 写者；仍按当前有效期限检查并从独立文件重新解析回执。
    read = operations.read_gateway_control_operation

    def write(path, payload):
        assert path.parent == paths.root / "control_operations"
        if (armed := io._armed_request_deadline()) is not None:
            io._check_http_lock_deadline(armed, io._effective_request_lock_deadline(armed))
        path.write_text(json.dumps(payload), encoding="utf-8")

    monkeypatch.setattr(operations, "try_gateway_control_operation_transition", lambda *_: nullcontext(True))
    monkeypatch.setattr(operations, "read_gateway_control_operation", lambda p, op, **kw: read(p, op, read_only=True))
    monkeypatch.setattr(operations, "write_json_file_atomic", write)
    monkeypatch.setattr(operations, "_control_operation_thread_id", lambda *_: "thread")
    monkeypatch.setattr(operations, "command_completed", lambda *_: None)
    monkeypatch.setattr(operations, "execute_gateway_conversation_control", deliver)
    monkeypatch.setattr(stops, "freeze_stop_manifest", lambda *a, **kw: {**_manifest(clock, root="root"), "frozen_at": 0})
    monkeypatch.setattr(stops, "publish_stop_manifest", lambda a, p, s, m, *args, **kw: {**m, "frozen_at": clock.now})
    monkeypatch.setattr(stops, "_owner_missing_proofs", lambda *_: [])
    monkeypatch.setattr(stops, "redeliver_stop_interrupts", lambda *a, **kw: None)
    monkeypatch.setattr(control_service, "_request_agent_for_scope", resolve)
    monkeypatch.setattr(control_service, "_request_unmanaged_pty_stop", lambda *_: ())
    monkeypatch.setattr(control_service, "interrupt_by_name", lambda *_: False)
    monkeypatch.setattr(control_service, "_cancel_request_execution", lambda *a, **kw: None)
    monkeypatch.setattr(named_work, "active_task_runtime_interrupt_names", lambda *a, **kw: ())
    monkeypatch.setattr(input_dependencies, "cancel_task_inputs", lambda *_: None)
    monkeypatch.setattr(task_resources, "freeze_task_resources", lambda *a, **kw: None)
    monkeypatch.setattr(process_resource_stop, "freeze_process_stop", lambda *a, **kw: None)
    with io.gateway_request_deadline_scope(30, http=True) as budget:
        first = operations.execute_gateway_control_operation(
            agent, paths, parse_conversation_control("/stop"), scope, command_text="/stop")
    assert calls == [("agent-run", "attempt")] and link.status == "interrupted"
    persisted = operations.read_gateway_control_operation(paths, first.operation_id)
    assert first.state == persisted.state and first.state != "completed"
    assert persisted.stop_manifest.get("pending_authority_close")
    assert checkpoints == [persisted.stop_manifest["pending_authority_close"]]
    assert checkpoints[0][0]["attempt_id"] == "attempt"
    assert persisted.result.get("delivery_status", "unknown") == "unknown"
    # 冷读磁盘：在补证期之后仍须继续重试原关闭，但不能为过期证明签署自动晋升。
    stops._INDEXES.clear()
    if expiry == "late":
        clock.now += 601
    operations.drain_stop_obligations(agent, paths)
    mid = operations.read_gateway_control_operation(paths, first.operation_id)
    assert mid.stop_manifest.get("pending_authority_close") and operations._stop_needs_drive(mid)
    if expiry == "late":
        stops.settle_stop_obligation(paths, first.operation_id)
        assert operations.reconcile_gateway_control_operation(agent, paths, first.operation_id) == mid
        assert stops.due_stop_obligations(paths)[0] == [first.operation_id]
    assert not cancelled and calls == [("agent-run", "attempt")] * 2
    clock.now += 3
    operations.drain_stop_obligations(agent, paths)
    final = operations.read_gateway_control_operation(paths, first.operation_id)
    assert cancelled == ["cancelled"] and calls == [("agent-run", "attempt")] * 3
    assert "pending_authority_close" not in final.stop_manifest
    assert not operations._stop_needs_drive(final)
    if expiry == "late":
        assert final.state == "physical_exit_unconfirmed"


def _quiet_lane(lane, monkeypatch, count):
    paths, scope, clock = lane
    receipts, checks, wakes = {}, Counter(), []
    for i in range(count):
        scoped = replace(scope, metadata={"message_id": f"synthetic-{i}"})
        op, digest = operations.gateway_control_operation_identity(scoped, "/stop")
        receipt = operations._new_control_operation_receipt(scoped, "stop", "/stop", op, digest)
        receipts[op] = replace(receipt, state="stop_convergence_pending", stop_manifest=_manifest(clock, request=f"q-{i}"))
        assert stops.note_stop_obligation(paths, op)

    def prove(_agent, _paths, receipt, *, automatic):
        assert automatic and operations._receipt_scope(receipt).resolved_owner == scope.resolved_owner
        checks[receipt.stop_manifest["acted"]["requests"][0]] += 1
        return receipt

    monkeypatch.setattr(operations, "try_gateway_control_operation_transition", lambda *_: nullcontext(True))
    monkeypatch.setattr(operations, "read_gateway_control_operation", lambda _paths, op: receipts[op])
    monkeypatch.setattr(operations, "_continue_stop_operation_locked", prove)
    monkeypatch.setattr(recovery_pending_index, "RecoveryPendingIndex", lambda *a, **kw: None)
    unregister = stops.register_stop_obligation_waker(paths, lambda: wakes.append(clock.now))

    def tick(request=""):
        if request:
            recovery_pending_index.record_canonical_change(paths.terminal / f"{request}.json")
        operations.drain_stop_obligations(None, paths)
        clock.now += 0.25

    for _ in range(160):
        tick()
    checks.clear()
    return tick, checks, wakes, unregister


@pytest.mark.parametrize("count", [0, 2, 24])
@pytest.mark.parametrize("noise", [False, True])
def test_minute_of_unrelated_terminals_does_not_accelerate_or_wake(lane, monkeypatch, count, noise):
    tick, checks, wakes, unregister = _quiet_lane(lane, monkeypatch, count)
    try:
        for _ in range(240):
            tick("unrelated" if noise else "")
        print(f"open={count} noise={noise} reproofs={sum(checks.values())} wakes={len(wakes)}")
        assert not wakes
        assert checks == {f"q-{i}": 2 for i in range(count)}
    finally:
        unregister()


def test_only_matching_receipt_is_roused_and_steady_rate_never_exceeds_base(lane, monkeypatch):
    tick, checks, wakes, unregister = _quiet_lane(lane, monkeypatch, 2)
    try:
        tick("q-0")
        tick()
        assert wakes and checks == {"q-0": 1}
        for _ in range(238):
            tick("q-0")
        assert 1 <= checks["q-0"] <= 30 and checks["q-1"] == 2
    finally:
        unregister()


def test_plain_io_deadline_ends_this_queue_pass_only(lane, monkeypatch):
    paths, scope, _ = lane
    seen, errors = [], []
    requests = [f"{scope.channel}-one", f"{scope.channel}-two"]
    for request in requests:
        (paths.inbox / f"{request}.json").write_text('{"cancel_requested":true}', encoding="utf-8")

    def settle(_paths, path, _payload, **_kw):
        seen.append(path.stem)
        if len(seen) == 1:
            raise BlockingIOError("local IO budget")
        return True

    monkeypatch.setattr(io, "try_gateway_turn_transition", lambda *_: nullcontext(True))
    monkeypatch.setattr(queue_service, "settle_pending_stop_locked", settle)
    monkeypatch.setattr(gateway_logging, "_report_gateway_side_effect_error", lambda *args: errors.append(args))
    manifest = {"acted": {"requests": requests}}
    stops.settle_marked_queued_stops(None, paths, scope, manifest)
    assert not errors and seen == requests[:1]
    stops.settle_marked_queued_stops(None, paths, scope, manifest)
    assert seen == requests[:1] + requests
