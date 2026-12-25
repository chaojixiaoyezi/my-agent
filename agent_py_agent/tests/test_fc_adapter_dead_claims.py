"""飞书适配器被杀后重启：已死进程认领着的消息和回复马上接着办，活着的、说不清的照旧等租约到期。"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.adapter import dead_claims
from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    PendingGatewayReply,
)
from agent_py_agent.agent.adapter.ingress import (
    GatewayAdapterDeliveryWorker,
    GatewayIngressAdvance,
    GatewayIngressStore,
    build_gateway_ingress_record,
)
from agent_py_agent.agent.gateway_parts import daemon_metadata
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.user_space import kept_files

# 租约 120 秒；接手只该花一眨眼，给慢机器留够余量也远不到租约。
_AT_ONCE_SECONDS = 20.0


@pytest.fixture
def spool(tmp_path):
    gateway = tmp_path / "gateway"
    gateway.mkdir()
    with kept_files.writable_process_scope():
        kept_files.enable_gateway_on_startup(gateway)
        yield gateway / "channel-delivery"
    kept_files.close_connections(gateway, scope="gateway")


@pytest.fixture
def other_process():
    """一个真的子进程：先活着，叫它死才死。"""
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    identity = build_process_identity(child.pid)

    def die():
        child.kill()
        child.wait()

    try:
        yield identity, die
    finally:
        die()
        child.stdin.close()


def _name(monkeypatch, kind, identity):
    with monkeypatch.context() as inside:
        inside.setattr(daemon_metadata, "build_process_identity", lambda: identity)
        return dead_claims.claimant_name(kind)


def _message(number, *, chat="oc-room"):
    return build_gateway_ingress_record(
        channel="feishu", user_id="ou-alice", conversation_id=chat, provider_message_id=f"om-{chat}-{number}",
        content=f"第 {number} 条", metadata={"owner_id": "channel/feishu/ou-alice"}, timestamp=float(number),
        now=1000.0 + number,
    )


def _ingress_worker(store, replies, done):
    return GatewayAdapterDeliveryWorker(
        store,
        reply_worker=GatewayReplyDeliveryWorker(replies, poll_response=lambda _r: None, deliver_response=lambda _r, _t: True),
        prepare_payload=lambda _r: {"kind": "ask", "prompt": "x", "metadata": {}},
        submit_payload=lambda r: {"request_id": f"req-{r.provider_message_id}", "status": "queued"},
        advance_submission=lambda _r: GatewayIngressAdvance("placeholder_ready", ""),
        handoff_reply=lambda r: done.append(r.provider_message_id),
    )


def _until(condition):
    deadline = time.monotonic() + _AT_ONCE_SECONDS
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def test_messages_claimed_by_a_killed_adapter_go_on_at_once_in_order(spool, monkeypatch, other_process):
    identity, die = other_process
    store, done = GatewayIngressStore(spool), []
    first, second, third = records = [_message(n) for n in (1, 2, 3)]
    for record in records:
        store.put_if_absent(record)
    assert store.claim(first, owner=_name(monkeypatch, "adapter-ingress", identity), now=time.time(), ttl=120.0)
    die()
    # 队头还认领着：没有接手这一步，这个会话的三条都轮不到。
    assert store.due_lane_heads(time.time(), urgent=False, limit=4) == []

    worker = _ingress_worker(store, GatewayReplyDeliveryStore(spool), done)
    worker.start()
    try:
        assert _until(lambda: len(done) == 3)
    finally:
        worker.stop()
    assert done == [record.provider_message_id for record in (first, second, third)]


def test_a_started_reply_goes_on_with_the_same_key_and_only_once(spool, monkeypatch, other_process):
    identity, die = other_process
    store, sent = GatewayReplyDeliveryStore(spool), []
    owner = _name(monkeypatch, "adapter-reply", identity)
    store.put_if_absent(PendingGatewayReply("req-1", "feishu", "ou-alice", "om-1"))
    with monkeypatch.context() as inside:
        inside.setattr(daemon_metadata, "build_process_identity", lambda: identity)
        before = GatewayReplyDeliveryWorker(store, poll_response=lambda _r: "答好了", deliver_response=lambda _r, _t: True)
        claimed = store.claim(store.pending()[0], owner=owner, now=time.time(), ttl=120.0)
        before._claim_owner = owner
        started = before._start_dispatch(claimed, "答好了", ("final", 0))
    key = started.dispatch["message_key"]
    die()
    assert store.due(time.time()) == []

    class Channel:
        provider_idempotent_delivery = True
        provider_idempotency_window_seconds = 3600.0

        def deliver(self, record, text):
            sent.append((record.dispatch["message_key"], text))
            return True

    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _r: "答好了", deliver_response=Channel().deliver,
                                        poll_interval=0.05)
    worker.start()
    try:
        assert _until(lambda: store.was_sent("req-1"))
    finally:
        worker.stop()
    assert sent == [(key, "答好了")]


@pytest.mark.parametrize("who", ["alive", "other-host", "previous-version", "configured-name"])
def test_whoever_may_still_be_working_keeps_the_claim(spool, monkeypatch, other_process, who):
    identity, die = other_process
    owner = {
        "alive": _name(monkeypatch, "adapter-ingress", identity),
        "other-host": _name(monkeypatch, "adapter-ingress", {**identity, "host_id": "0" * 32}),
        "previous-version": f"adapter-ingress:{identity['pid']}:{'a' * 32}",
        "configured-name": "team:adapter:one",
    }[who]
    if who != "alive":
        die()
    inbound, replies = GatewayIngressStore(spool), GatewayReplyDeliveryStore(spool)
    inbound.put_if_absent(_message(1))
    replies.put_if_absent(PendingGatewayReply("req-1", "feishu", "ou-alice", "om-1"))
    now = time.time()
    claimed = inbound.claim(_message(1), owner=owner, now=now, ttl=120.0)
    held = replies.claim(replies.pending()[0], owner=owner, now=now, ttl=120.0)
    assert dead_claims.release_dead_claims(inbound) == dead_claims.release_dead_claims(replies) == 0
    assert inbound.pending() == [claimed] and replies.pending() == [held]
    # 租约到期以后，谁认领的都一样可以接手。
    assert inbound.due(now + 121) == [claimed] and replies.due(now + 121) == [held]


def test_a_reused_process_number_is_not_the_old_claimant(monkeypatch):
    mine = build_process_identity()
    start = mine["start_time"]
    older = start - 1 if isinstance(start, int) else "1:000001"
    assert not dead_claims.claimant_is_dead(_name(monkeypatch, "adapter-reply", mine))
    assert dead_claims.claimant_is_dead(_name(monkeypatch, "adapter-reply", {**mine, "start_time": older}))


def test_every_page_of_dead_claims_is_released_and_nothing_else_changes(spool, monkeypatch, other_process):
    identity, die = other_process
    dead, living = _name(monkeypatch, "adapter-ingress", identity), dead_claims.claimant_name("adapter-ingress")
    store, now = GatewayIngressStore(spool), time.time()
    claimed = {}
    for number in range(300):
        record = _message(number, chat=f"oc-{number}")
        store.put_if_absent(record)
        claimed[record.ingress_id] = store.claim(
            record, owner=living if number % 50 == 0 else dead, now=now, ttl=60.0 + number % 7)
    late = _message(1, chat="oc-late")
    waiting = replace(late, next_attempt_at=now + 90.0)
    store.put_if_absent(waiting)
    die()
    assert dead_claims.release_dead_claims(store) == 294
    left, after = {}, None
    while True:
        page, after = store.pending_page(after=after)
        left.update((record.ingress_id, record) for record in page)
        if after is None:
            break
    assert left.pop(late.ingress_id) == waiting
    assert left == {key: record if record.claim_owner == living else replace(record, claim_owner="", claim_expires_at=0.0)
                    for key, record in claimed.items()}
    assert len(store.due_lane_heads(time.time(), urgent=False, limit=400)) == 294
    assert dead_claims.release_dead_claims(store) == 0


def test_the_look_happens_once_and_a_failed_look_only_means_waiting(spool, monkeypatch):
    store, done, looks, looked = GatewayIngressStore(spool), [], [], threading.Event()

    def refuse(after):
        looks.append(after)
        looked.set()
        raise ProjectionReadUnavailableError("busy", reason="projection_generation_changed", retryable=True)

    monkeypatch.setattr(store, "waiting_page", refuse)
    worker = _ingress_worker(store, GatewayReplyDeliveryStore(spool), done)
    worker._poll_interval = 0.01
    worker.start()
    try:
        assert looked.wait(_AT_ONCE_SECONDS)
        for number in (1, 2):
            worker.enqueue(_message(number))
            assert _until(lambda expected=number: len(done) == expected)
    finally:
        worker.stop()
    assert len(looks) == 1
