"""0b：准入循环（L01）、到期恢复公平（L04）、锁外事实与忙记录延后（L02）、请求截止到首锁（L07）。

三个假时钟变体复现 w50：A 以 provider_transient_resume 回队后保留钉住 claim，B 在 31 ms 后到达。
每个变体都核对车道与 claim 身份、最终前进、恰好一次效果、取消与最终责任。
"""
from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import nullcontext
from contextvars import copy_context
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency.interrupt import register_interruptible
from agent_py_agent.agent.conversation import run_claim
from agent_py_agent.agent.conversation import store_claims as store_module
from agent_py_agent.agent.conversation.run_claim import (
    ConversationLaneDeferred,
    conversation_claim_interrupt_name,
)
from agent_py_agent.agent.gateway_parts import (
    http_handlers,
    http_lanes,
    request_binding,
    request_context,
)
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import request_worker as rw
from agent_py_agent.agent.gateway_parts.bounded_http_server import GatewayBoundedHTTPServer
from agent_py_agent.agent.gateway_parts.http_routes import GATEWAY_HTTP_ROUTES
from agent_py_agent.agent.gateway_parts.io import (
    GatewayLockDeadlineExpired,
    gateway_request_deadline_scope,
    gateway_request_remaining_seconds,
    gateway_turn_transition,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.queue_service import (
    claim_request,
    settle_pending_stop_locked,
)
from agent_py_agent.agent.gateway_parts.recovery import (
    ProviderTransientResume,
    _commit_gateway_terminal_request,
    _terminal_gateway_request_payload,
    requeue_provider_transient_processing,
    terminalize_gateway_request_file,
)
from agent_py_agent.tests.gateway_pending_samples import pending_samples
from agent_py_agent.tests.test_gateway_request_runtime_errors import _make_agent

_SESSION = {"channel": "chat", "channel_conversation_id": "session-1",
            "canonical_user_id": "owner-a", "channel_user_id": "owner-a"}


# 类用途: 只替换 request_worker 的墙钟，派发顺序/到期判断按测试推进；单调钟与睡眠保持真实。
class _FakeWallClock:
    def __init__(self) -> None:
        self.now = time.time()

    def time(self) -> float:
        return self.now


@pytest.fixture()
def clock(monkeypatch):
    fake = _FakeWallClock()
    monkeypatch.setattr(rw, "time", SimpleNamespace(time=fake.time, monotonic=time.monotonic, sleep=time.sleep))
    return fake


@pytest.fixture()
def admission(monkeypatch):
    fresh = rw.GatewayAdmission()
    monkeypatch.setattr(rw, "admission", fresh)
    return fresh


@pytest.fixture()
def gateway(tmp_path):
    agent, paths = _make_agent(tmp_path)
    thread = agent.conversation_store.threads.get_or_create(dict(_SESSION))
    return SimpleNamespace(agent=agent, paths=paths, store=agent.conversation_store, thread_id=thread.thread_id)


def _ask(request_id: str, created_at: float, *, owner: str = "owner-a", session: str = "session-1", **extra) -> dict:
    conversation = {**_SESSION, "channel_conversation_id": session, "canonical_user_id": owner,
                    "channel_user_id": owner}
    return {"id": request_id, "kind": "ask", "prompt": f"prompt {request_id}", "status": "pending",
            "user_id": owner, "created_at": created_at, "conversation": conversation, **extra}


def _enqueue(paths, payload: dict):
    path = paths.inbox / f"{payload['id']}.json"
    write_json_file_atomic(path, payload)
    return path


# 类用途: 代替 executor 的 submit：记录认领，名额要等“工作线程”显式归还，与真实执行器同一责任。
class _Executor:
    def __init__(self) -> None:
        self.claims: dict[str, list] = {}

    def submit(self, claim, user_key, conversation_key) -> None:
        self.claims.setdefault(claim.request_id, []).append((claim, user_key, conversation_key))

    def finish(self, request_id: str) -> None:
        _claim, user_key, conversation_key = self.claims[request_id][-1]
        rw.admission.release(user_key, conversation_key=conversation_key)

    def latest(self, request_id: str):
        return self.claims[request_id][-1][0]


def _dispatch(paths, executor: _Executor) -> int:
    return rw.dispatch_pending_requests(paths, rw.AdmissionLimits(4, 8), executor.submit)


def _lane_context(gateway, claim):
    payload = read_json_file(claim.path)
    return request_context.GatewayAskRunContext(
        gateway.agent, payload, claim.path, gateway.paths.responses / claim.path.name, claim.request_id, None,
    )


def _run_lane(gateway, claim) -> dict:
    context = _lane_context(gateway, claim)
    with request_binding.gateway_conversation_execution_lane(context, gateway.thread_id) as lane_claim:
        return dict(lane_claim)


def _terminalize(gateway, request_id: str, status: str = "done") -> None:
    path = gateway.paths.processing / f"{request_id}.json"
    target = gateway.paths.done if status == "done" else gateway.paths.failed
    terminalize_gateway_request_file(
        gateway.paths, path, target, request_id, conversation_store=gateway.store,
        terminal_response={"id": request_id, "status": status, "ok": status == "done"},
    )


def _pin_ids(admission_state) -> set[str]:
    return {pin.request_id for pin in admission_state.conversation_pins().values()}


def _terminal_count(paths, request_id: str) -> int:
    return int((paths.terminal / f"{request_id}.json").exists())


# 函数用途: 复现 w50 前半段：A 首次取得钉住车道，供应商临时故障回队（保留 claim、退回名额）。
def _w50_requeued_a(gateway, executor, clock) -> tuple[str, float]:
    paths = gateway.paths
    _enqueue(paths, _ask("A", clock.now - 100))
    assert _dispatch(paths, executor) == 1
    first = _run_lane(gateway, executor.latest("A"))
    assert first["task_id"] == "gateway:A" and first["recover_same_task_only"] is True
    assert requeue_provider_transient_processing(
        paths, paths.processing / "A.json", "A", ProviderTransientResume(1, "PROVIDER_TRANSIENT", gateway.store),
    )
    executor.finish("A")  # worker 退出：内存名额归还，持久 claim 仍钉给 A
    requeued = read_json_file(paths.inbox / "A.json")
    assert requeued["conversation_claim"]["task_id"] == "gateway:A"
    held = gateway.store.claims.load(gateway.thread_id)
    assert held["claim_id"] == first["claim_id"] and held["status"] == "running"
    return first["claim_id"], float(requeued["not_before_at"])


# ---------------------------------------------------------------- L01 三变体


def test_w50_ordinary_recovery_keeps_b_queued_without_slot(gateway, clock, admission):
    """变体一：A 回队 31 ms 后 B 到达；B 留在 inbox 不占名额，A 到期后原地接续，然后 B 前进。"""
    paths, executor = gateway.paths, _Executor()
    first_claim_id, due_at = _w50_requeued_a(gateway, executor, clock)
    assert _pin_ids(admission) == {"A"}

    clock.now += 0.031
    _enqueue(paths, _ask("B", clock.now))
    _enqueue(paths, _ask("C", clock.now + 0.001, cancel_requested=True, turn_phase="closing"))
    for _ in range(3):
        assert _dispatch(paths, executor) == 0
    assert "B" not in executor.claims and "C" not in executor.claims
    assert read_json_file(paths.inbox / "B.json")["admission_wait_reason"] == "conversation_pinned"
    assert admission.snapshot()["per_conversation"] == {}

    # 取消：钉住期间排队的 C 由停止直接结清，不占名额、不执行。
    with gateway_turn_transition(paths, "C"):
        assert settle_pending_stop_locked(paths, paths.inbox / "C.json", read_json_file(paths.inbox / "C.json"))
    assert _terminal_count(paths, "C") == 1

    clock.now = due_at + 0.1
    assert _dispatch(paths, executor) == 1
    assert [claim.request_id for claim in (row[0] for rows in executor.claims.values() for row in rows)] == ["A", "A"]
    resumed = _run_lane(gateway, executor.latest("A"))
    assert resumed["task_id"] == "gateway:A"
    assert resumed["acquisition"]["reason"] == "same_task_released"
    assert resumed["previous_claim"]["claim_id"] == first_claim_id
    _terminalize(gateway, "A")
    executor.finish("A")
    assert gateway.store.claims.load(gateway.thread_id)["status"] == "finished"
    assert _pin_ids(admission) == set()

    assert _dispatch(paths, executor) == 1
    b_lane = _run_lane(gateway, executor.latest("B"))
    assert b_lane["task_id"] == "gateway:B" and b_lane["acquisition"]["reason"] == "previous_finished"
    _terminalize(gateway, "B")
    executor.finish("B")
    # 恰好一次效果与最终责任：每条请求唯一终态，C 从未执行，claim 由最后终态结清，钉住与名额归零。
    assert [len(executor.claims[key]) for key in ("A", "B")] == [2, 1] and "C" not in executor.claims
    assert [_terminal_count(paths, key) for key in ("A", "B", "C")] == [1, 1, 1]
    assert gateway.store.claims.load(gateway.thread_id)["status"] == "finished"
    assert _pin_ids(admission) == set() and admission.snapshot()["total"] == 0
    assert not list(paths.inbox.glob("*.json")) and not list(paths.processing.glob("*.json"))


@pytest.mark.parametrize("binding", ["kept", "lost"])
def test_w50_restart_with_b_first(gateway, clock, admission, monkeypatch, binding):
    """变体二：重启丢掉内存钉住，B 排在 A 前；写前绑定在场时扫描先认出 A，丢失时 B 被 claim 拒绝后让出。"""
    paths, executor = gateway.paths, _Executor()
    first_claim_id, due_at = _w50_requeued_a(gateway, executor, clock)
    restarted = rw.GatewayAdmission()
    monkeypatch.setattr(rw, "admission", restarted)
    claim_path = gateway.store.storage.background_claim_path(gateway.thread_id)
    held = json.loads(claim_path.read_text(encoding="utf-8"))
    held["owner_process"] = {**held["owner_process"], "pid": 999_999_999, "start_time": 1}
    claim_path.write_text(json.dumps(held), encoding="utf-8")
    if binding == "lost":
        payload = read_json_file(paths.inbox / "A.json")
        payload.pop("conversation_claim")
        write_json_file_atomic(paths.inbox / "A.json", payload)

    clock.now += 0.031
    _enqueue(paths, _ask("B", clock.now))
    order = [request.path.stem for request in rw._fair_dispatch_order(pending_samples(paths), {}, clock.now)]
    assert order == ["B", "A"]  # 重启后 B 先被扫描到
    _dispatch(paths, executor)
    if binding == "kept":
        assert "B" not in executor.claims
        assert read_json_file(paths.inbox / "B.json")["admission_wait_reason"] == "conversation_pinned"
    else:
        assert len(executor.claims["B"]) == 1
        context = _lane_context(gateway, executor.latest("B"))
        with pytest.raises(ConversationLaneDeferred) as deferred:
            with request_binding.gateway_conversation_execution_lane(context, gateway.thread_id):
                pytest.fail("B 不能越过 A 的钉住 claim")
        assert deferred.value.reason == "conversation_pinned" and deferred.value.holder_task_id == "gateway:A"
        worker_context = SimpleNamespace(request_payload=read_json_file(executor.latest("B").path),
                                         processing_path=executor.latest("B").path, request_id="B",
                                         worker_id="worker-test", agent=gateway.agent)
        assert rw._requeue_lane_deferred(worker_context, paths, deferred.value)
        executor.finish("B")  # 名额归还
        requeued_b = read_json_file(paths.inbox / "B.json")
        assert requeued_b["created_at"] == pytest.approx(clock.now) and "conversation_claim" not in requeued_b
        assert "pending_admission_attempt" not in requeued_b
        assert restarted.snapshot()["total"] == 0
        assert _dispatch(paths, executor) == 0 and len(executor.claims["B"]) == 1
    assert _pin_ids(restarted) == {"A"}
    assert gateway.store.claims.load(gateway.thread_id)["claim_id"] == first_claim_id

    clock.now = due_at + 0.1
    _dispatch(paths, executor)
    assert len(executor.claims["A"]) == 2
    resumed = _run_lane(gateway, executor.latest("A"))
    assert resumed["task_id"] == "gateway:A" and resumed["acquisition"]["reason"] == "owner_process_stale"
    _terminalize(gateway, "A")
    executor.finish("A")
    _dispatch(paths, executor)
    assert _run_lane(gateway, executor.latest("B"))["task_id"] == "gateway:B"
    _terminalize(gateway, "B")
    executor.finish("B")
    assert [_terminal_count(paths, key) for key in ("A", "B")] == [1, 1]
    assert gateway.store.claims.load(gateway.thread_id)["status"] == "finished"
    assert _pin_ids(restarted) == set() and restarted.snapshot()["total"] == 0


def test_w50_slot_release_variant_closes_isolated_pin_only_on_proof(gateway, clock, admission):
    """变体三（让槽）：A 让出名额后在排队中被取消（隔离/终态）却留下 running 钉住；
    状态不明时保留对账，证实已终态后按精确 claim_id 关闭，迟到收尾/续约被围栏挡住。"""
    paths, executor = gateway.paths, _Executor()
    orphan_claim_id, _due_at = _w50_requeued_a(gateway, executor, clock)
    payload = read_json_file(paths.inbox / "A.json")
    payload.update(cancel_requested=True, turn_phase="closing")
    write_json_file_atomic(paths.inbox / "A.json", payload)
    with gateway_turn_transition(paths, "A"):
        # 旧版本在队列取消时发布规范终态，但未收尾已让槽的持久 claim。
        legacy_terminal = _terminal_gateway_request_payload("A", payload, {
            "id": "A", "ok": False, "status": "cancelled", "error_code": "CANCELLED",
        })
        _commit_gateway_terminal_request(paths, paths.inbox / "A.json", paths.failed, "A", legacy_terminal)
    assert _terminal_count(paths, "A") == 1
    assert gateway.store.claims.load(gateway.thread_id)["status"] == "running"  # 孤儿钉住

    clock.now += 0.031
    _enqueue(paths, _ask("B", clock.now))
    assert _dispatch(paths, executor) == 1  # 扫描对账：A 已不在队列，内存钉住按同一记录删除
    claim_b = executor.latest("B")

    # 状态不明（原请求 T 被占）：不关闭，钉住给 A 对账，B 让出。
    held, release = threading.Event(), threading.Event()

    def hold_a_turn():
        with gateway_turn_transition(paths, "A"):
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold_a_turn, daemon=True)
    holder.start()
    assert held.wait(5)
    try:
        with pytest.raises(ConversationLaneDeferred):
            _run_lane(gateway, claim_b)
    finally:
        release.set()
        holder.join(5)
    assert gateway.store.claims.load(gateway.thread_id)["claim_id"] == orphan_claim_id
    assert _pin_ids(admission) == {"A"}

    # 持有者车道仍存活（本进程仍登记中断名）：即使已终态也不关闭。
    with register_interruptible(conversation_claim_interrupt_name(orphan_claim_id)):
        with pytest.raises(ConversationLaneDeferred):
            _run_lane(gateway, claim_b)
    assert gateway.store.claims.load(gateway.thread_id)["claim_id"] == orphan_claim_id

    # 证据齐全：原请求已终态且车道已退出，按精确 claim_id 关闭孤儿钉住，B 立即取得车道。
    lane = _run_lane(gateway, claim_b)
    assert lane["task_id"] == "gateway:B"
    previous = lane["previous_claim"]
    assert previous["claim_id"] == orphan_claim_id and previous["task_id"] == "gateway:A"
    assert previous["status"] == "failed" and previous["last_error"]["type"] == "GatewayConversationPinOrphaned"
    assert _pin_ids(admission) == {"B"}
    # 围栏：A 迟到的收尾与续约都不能动 B 的 claim。
    assert gateway.store.claims.finish({"thread_id": gateway.thread_id, "expected_task_id": "gateway:A",
                                        "recover_same_task_only": True, "status": "finished"}) is None
    assert gateway.store.claims.renew({"thread_id": gateway.thread_id, "claim_id": orphan_claim_id}) is None
    assert gateway.store.claims.load(gateway.thread_id)["claim_id"] == lane["claim_id"]
    _terminalize(gateway, "B")
    executor.finish("B")
    assert len(executor.claims["B"]) == 1 and [_terminal_count(paths, key) for key in ("A", "B")] == [1, 1]
    assert gateway.store.claims.load(gateway.thread_id)["status"] == "finished" and _pin_ids(admission) == set()


def test_missing_original_request_closes_pin_but_unknown_terminal_is_kept(gateway, clock, admission, monkeypatch):
    paths, executor = gateway.paths, _Executor()
    orphan_claim_id, _due_at = _w50_requeued_a(gateway, executor, clock)
    (paths.inbox / "A.json").unlink()  # 原请求三处都不存在
    _enqueue(paths, _ask("B", clock.now + 1))
    assert _dispatch(paths, executor) == 1
    claim_b = executor.latest("B")
    original_exists = request_binding.gateway_terminal_exists

    def terminal_unknown_for_a(paths_, name, **kwargs):
        if name == "A.json":
            raise rw.DataCorruptionError("terminal unknown")
        return original_exists(paths_, name, **kwargs)

    monkeypatch.setattr(request_binding, "gateway_terminal_exists", terminal_unknown_for_a)
    with pytest.raises(ConversationLaneDeferred):
        _run_lane(gateway, claim_b)
    assert gateway.store.claims.load(gateway.thread_id)["claim_id"] == orphan_claim_id  # 身份未知保留对账
    monkeypatch.undo()
    lane = _run_lane(gateway, claim_b)
    assert lane["previous_claim"]["claim_id"] == orphan_claim_id
    assert lane["previous_claim"]["last_error"]["message"] == "original gateway request missing: A"


def test_claim_wait_deadline_returns_slot_and_keeps_conversation_order(gateway, clock, admission, monkeypatch):
    """普通后台持有车道：B 等到截止后让出（名额归还），会话钉给 B，后到的 C 不能插队。"""
    paths, executor = gateway.paths, _Executor()
    background = gateway.store.claims.acquire({"thread_id": gateway.thread_id, "task_id": "bg-task",
                                                "reason": "background", "lease_seconds": 600})
    _enqueue(paths, _ask("B", clock.now))
    assert _dispatch(paths, executor) == 1
    ticks = iter([0.0] + [request_binding.GATEWAY_CLAIM_WAIT_SECONDS + 1.0] * 8)
    monkeypatch.setattr(run_claim, "_monotonic", lambda: next(ticks))
    with pytest.raises(ConversationLaneDeferred) as deferred:
        _run_lane(gateway, executor.latest("B"))
    assert deferred.value.reason == "claim_wait_expired" and deferred.value.holder_task_id == "bg-task"
    context = SimpleNamespace(request_payload=read_json_file(executor.latest("B").path),
                              processing_path=executor.latest("B").path, request_id="B",
                              worker_id="worker-test", agent=gateway.agent)
    assert rw._requeue_lane_deferred(context, paths, deferred.value)
    executor.finish("B")
    assert admission.snapshot()["total"] == 0 and _pin_ids(admission) == {"B"}
    assert gateway.store.claims.load(gateway.thread_id)["claim_id"] == background["claim_id"]
    queued = read_json_file(paths.inbox / "B.json")
    assert not request_binding.gateway_request_is_active_turn_recovery(queued, "B")
    assert rw.gateway_conversation_execution_identity(queued) == {
        "execution_attempt_id": executor.latest("B").execution_attempt_id,
        "lease_epoch": executor.latest("B").lease_epoch,
    }

    # 重启清除内存后仍从规范队列代次找回排位。
    monkeypatch.setattr(rw, "admission", rw.GatewayAdmission())
    _enqueue(paths, _ask("C", clock.now + 0.5))
    clock.now += 0.5
    assert _dispatch(paths, executor) == 0
    assert read_json_file(paths.inbox / "C.json")["admission_wait_reason"] == "conversation_pinned"
    clock.now += rw.GATEWAY_LANE_DEFER_SECONDS + 0.1
    assert _dispatch(paths, executor) == 1 and len(executor.claims["B"]) == 2 and "C" not in executor.claims


def test_pin_matches_request_and_epoch_before_granting_slot(admission):
    key = "owner-a\x1fchat\x1fsession-1"
    admission.pin_conversation(key, rw.ConversationPin("A", 3, "thread-1"))
    common = dict(user_key="owner-a", user_limit=4, global_limit=8, conversation_key=key)
    assert admission.try_acquire_report(**common, request_id="B", lease_epoch=9) == "conversation_pinned"
    assert admission.try_acquire_report(**common, request_id="A", lease_epoch=2) == "conversation_pinned"
    assert admission.try_acquire_report(**common, request_id="A", lease_epoch=3) == ""
    admission.release("owner-a", conversation_key=key)
    # 扫描推断不覆盖权威钉住；释放只解除同一原请求。
    admission.pin_conversation(key, rw.ConversationPin("B"), replace=False)
    assert admission.release_conversation_pin(key, "B") is False
    assert _pin_ids(admission) == {"A"}
    stale = list(admission.conversation_pins().items())
    admission.pin_conversation(key, rw.ConversationPin("A", 4, "thread-1"))
    assert admission.drop_stale_pins(stale) == 0  # 版本复核：已被重新登记的钉住保留
    assert admission.release_conversation_pin(key, "A", expected_lease_epoch=4) is True and _pin_ids(admission) == set()


# ---------------------------------------------------------------- L04


def _recovery(request_id: str, created_at: float, now: float, *, owner: str, failures: int = 0, ready_age: float = 60.0):
    return _ask(request_id, created_at, owner=owner, session=f"s-{request_id}", priority="recovery",
                requeued_at=now - ready_age - 30, not_before_at=now - ready_age, processing_failure_count=failures)


def test_aged_due_recovery_gets_one_fair_share_per_owner(tmp_path, clock):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    now = clock.now
    for payload in (
        _recovery("x-rec-1", now - 900, now, owner="owner-x"),
        _recovery("x-rec-2", now - 800, now, owner="owner-x"),
        _recovery("y-rec-young", now - 700, now, owner="owner-y", ready_age=1.0),
        _recovery("y-rec-failed", now - 600, now, owner="owner-y", failures=1),
        _ask("x-fresh", now - 10, owner="owner-x", session="fresh-x"),
        _ask("y-fresh", now - 5, owner="owner-y", session="fresh-y"),
    ):
        _enqueue(paths, payload)
    order = [request.path.stem for request in rw._fair_dispatch_order(pending_samples(paths), {}, now)]
    # 每个 owner 每轮至多提升一条：x 的老化恢复按原 created_at 排到新请求前；未老化与达失败上限前的坏请求保持隔离。
    assert order == ["x-rec-1", "x-fresh", "y-fresh", "x-rec-2", "y-rec-young", "y-rec-failed"]


def test_continuous_fresh_load_cannot_starve_aged_recovery(tmp_path, clock, admission):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    _enqueue(paths, _recovery("rec", clock.now - 3600, clock.now, owner="owner-x"))
    executor = _Executor()
    for index in range(5):
        _enqueue(paths, _ask(f"fresh-{index}", clock.now, owner="owner-x", session=f"fresh-{index}"))
        rw.dispatch_pending_requests(paths, rw.AdmissionLimits(1, 8), executor.submit)
        claimed = list(executor.claims)
        for key in claimed:
            if executor.claims[key]:
                executor.finish(key)
        clock.now += 1
        if "rec" in executor.claims:
            break
    assert "rec" in executor.claims and len(executor.claims) == 1  # 第一轮即由老化份额取得唯一名额


# ---------------------------------------------------------------- L02


@pytest.mark.parametrize("held_lock", ["record_json", "turn_transition"])
def test_held_record_lock_does_not_block_unrelated_owner(tmp_path, admission, held_lock):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.user_space import kept_files

    with (kept_files.writable_process_scope(False) if held_lock == "record_json" else nullcontext()):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        rw.ensure_gateway_folders(paths)
        now = time.time()
        busy_path = _enqueue(paths, _ask("x-busy", now - 10, owner="owner-x", session="sx"))
        _enqueue(paths, _ask("y-free", now - 5, owner="owner-y", session="sy"))
        held, release = threading.Event(), threading.Event()

        def hold():
            lock = (gateway_io._locked_json_path(busy_path) if held_lock == "record_json"
                    else gateway_turn_transition(paths, "x-busy"))
            with lock:
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        assert held.wait(5)
        executor = _Executor()
        try:
            started = time.monotonic()
            assert _dispatch(paths, executor) == 1
            elapsed = time.monotonic() - started
        finally:
            release.set()
            holder.join(5)
        assert list(executor.claims) == ["y-free"] and elapsed < 1.0
        assert busy_path.exists() and admission.snapshot()["per_user"] == {"owner-y": 1}
        assert _dispatch(paths, executor) == 1 and "x-busy" in executor.claims  # 锁释放后下一轮照常认领


def test_queued_steer_facts_are_read_outside_admission_mutex(tmp_path, admission, monkeypatch):
    from agent_py_agent.agent.gateway_parts import queued_steer_expiry
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    _enqueue(paths, _ask("steer", time.time(), metadata={"expected_turn_id": "target-turn"}))
    observed = []
    answers = iter(["", "expired_target_turn"])

    def pre_acquire(_paths, _payload):
        observed.append(admission._lock.locked())
        return next(answers)

    monkeypatch.setattr(queued_steer_expiry, "queued_steer_pre_acquire", pre_acquire)
    expired = []
    monkeypatch.setattr(queued_steer_expiry, "expire_queued_steer_locked",
                        lambda *args, **kwargs: expired.append(args[2]["id"]))
    executor = _Executor()
    assert _dispatch(paths, executor) == 0
    # 锁外预检一次，占到会话名额后复核一次；目标在两次之间结束时名额退回并走原过期收口。
    assert observed == [False, False] and expired == ["steer"]
    assert admission.snapshot()["total"] == 0 and not executor.claims


# ---------------------------------------------------------------- L07


def _hold_lock(context_manager):
    held, release = threading.Event(), threading.Event()

    def run():
        with context_manager:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert held.wait(5)
    return thread, release


def test_one_monotonic_deadline_bounds_first_lock_only(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    record = paths.inbox / "r.json"
    write_json_file_atomic(record, {"id": "r"})
    thread, release = _hold_lock(gateway_turn_transition(paths, "held"))
    try:
        started = time.monotonic()
        with gateway_request_deadline_scope(0.2), pytest.raises(GatewayLockDeadlineExpired) as caught:
            with gateway_turn_transition(paths, "held"):
                pytest.fail("截止后不能取得被占的首锁")
        assert 0.15 <= time.monotonic() - started < 1.5
        assert caught.value.effect_outcome == "not_started" and isinstance(caught.value, BlockingIOError)
        # 同一截止贯穿后续等待：读返回锁忙报告而不是等待。
        with gateway_request_deadline_scope(0.05):
            time.sleep(0.06)
            assert gateway_request_remaining_seconds() == 0.0
            with gateway_io._locked_json_path(record):
                pass  # 无争用时到期也照常取得
        # 截止不传给其它线程（3.14t 线程继承上下文或 copy_context 也一样）。
        with gateway_request_deadline_scope(0.05):
            seen = []
            worker = threading.Thread(target=copy_context().run, args=(lambda: seen.append(gateway_request_remaining_seconds()),))
            worker.start()
            worker.join(5)
            assert seen == [None]
    finally:
        release.set()
        thread.join(5)


def test_started_or_nested_locks_keep_original_blocking_contract(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(paths)
    first = paths.inbox / "first.json"
    write_json_file_atomic(first, {"id": "first"})
    for mode in ("started", "nested"):
        thread, release = _hold_lock(gateway_turn_transition(paths, "contended"))
        timer = threading.Timer(0.3, release.set)
        timer.start()
        try:
            started = time.monotonic()
            with gateway_request_deadline_scope(0.05):
                if mode == "started":
                    write_json_file_atomic(first, {"id": "first", "n": 1})  # 首次落盘写：本请求已开工
                    with gateway_turn_transition(paths, "contended"):
                        pass
                else:
                    with gateway_turn_transition(paths, "outer"), gateway_turn_transition(paths, "contended"):
                        pass
            assert time.monotonic() - started >= 0.25  # 等到持有者释放，没有以截止为由半途放弃
        finally:
            timer.cancel()
            release.set()
            thread.join(5)


# 类用途: 回环 HTTP 处理器：先记录本请求剩余截止，再取被测试持有的首锁；截止到期回 not_started 503。
class _LockedHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def _serve(self):
        self.server.remaining.append((self.command, self.path.split("?", 1)[0], gateway_request_remaining_seconds()))
        try:
            with gateway_turn_transition(self.server.paths, "held-record"):
                pass
        except GatewayLockDeadlineExpired:
            http_handlers.send_gateway_lock_busy(self)
            return
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST = do_HEAD = do_DELETE = do_PUT = do_PATCH = _serve


class _DeadlineServer(GatewayBoundedHTTPServer):
    max_request_workers = 4
    max_outstanding_requests = 64
    request_socket_timeout = 2.0
    request_queue_timeout = 5.0


@pytest.fixture()
def deadline_server(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    monkeypatch.setattr(http_lanes, "HTTP_STATUS_LANE_DEADLINE_SECONDS", 0.2)
    monkeypatch.setattr(http_lanes, "HTTP_REQUEST_DEADLINE_SECONDS", 0.3)
    server = _DeadlineServer(("127.0.0.1", 0), _LockedHandler, control_lane_workers=2, pending_connection_limit=64)
    server.paths = gateway_paths_from_root(tmp_path / "gateway")
    rw.ensure_gateway_folders(server.paths)
    server.remaining = []
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _http(server, method: str, path: str) -> tuple[bytes, float]:
    started = time.monotonic()
    with socket.create_connection(server.server_address, timeout=5) as client:
        client.sendall(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n".encode())
        chunks = []
        while chunk := client.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks), time.monotonic() - started


def test_status_control_and_general_routes_return_503_by_deadline_while_lock_is_held(deadline_server):
    thread, release = _hold_lock(gateway_turn_transition(deadline_server.paths, "held-record"))
    try:
        for method, path, budget in (("GET", "/status", 0.2), ("POST", "/control", 0.3),
                                     ("POST", "/client/turn-stop", 0.3), ("POST", "/ask", 0.3),
                                     ("GET", "/result/some-request", 0.3)):
            raw, elapsed = _http(deadline_server, method, path)
            head, _, body = raw.partition(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.0 503") or head.startswith(b"HTTP/1.1 503"), (path, raw[:200])
            assert b"Retry-After: 1" in head
            assert json.loads(body) == {"ok": False, "error_code": "GATEWAY_LOCK_BUSY", "effect_outcome": "not_started",
                                        "retryable": True, "message": "Gateway 记录正忙，本次未执行，请稍后用同一请求重试。"}
            assert elapsed < budget + 1.0, (path, elapsed)
    finally:
        release.set()
        thread.join(5)
    raw, _elapsed = _http(deadline_server, "GET", "/status")
    assert b" 200 " in raw.split(b"\r\n", 1)[0]  # 锁释放后同一路由照常返回


def test_every_route_runs_under_one_request_deadline(deadline_server):
    seen = {(method, route.template) for method, routes in GATEWAY_HTTP_ROUTES.items() for route in routes}
    for method, template in sorted(seen):
        raw, _elapsed = _http(deadline_server, method, template.replace("*", "probe"))
        assert raw, (method, template)
    assert len(deadline_server.remaining) == len(seen)
    for method, path, remaining in deadline_server.remaining:
        assert remaining is not None and 0 <= remaining <= 0.3, (method, path, remaining)


def test_turn_stop_handler_reports_not_started_503(monkeypatch):
    from agent_py_agent.agent.gateway_parts import control_service

    def raise_busy(*_args, **_kwargs):
        raise GatewayLockDeadlineExpired("gateway request deadline expired before first lock")

    monkeypatch.setattr(control_service, "execute_client_turn_stop", raise_busy)
    sent = SimpleNamespace(status=None, headers=[])
    handler = SimpleNamespace(
        headers={}, close_connection=False, wfile=__import__("io").BytesIO(),
        _read_json=lambda: {"message_id": "m-1"},
        send_response=lambda status: setattr(sent, "status", status),
        send_header=lambda key, value: sent.headers.append((key, value)),
        end_headers=lambda: None,
    )
    http_handlers.handle_client_turn_stop(handler, SimpleNamespace(agent=object()))
    assert sent.status == 503 and ("Retry-After", "1") in sent.headers
    assert json.loads(handler.wfile.getvalue())["effect_outcome"] == "not_started"
