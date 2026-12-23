# LLM: 用真实 pending/sent 文件和 worker 入口注入崩溃，渠道和进程事实是假对象，不连接网络。
# 模块用途: 钉住外发意图、死亡证明、幂等恢复与旧 epoch 栅栏，不把租约到期当成死亡。
from __future__ import annotations

import errno
import os
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import delivery
from agent_py_agent.agent.adapter.base import BaseChannelAdapter
from agent_py_agent.agent.adapter.delivery import (
    GatewayClaimLeaseConfig,
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    PendingGatewayReply,
    deliver_host_envelope,
)
from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.adapter.manager import _gateway_delivery_key
from agent_py_agent.agent.conversation.channels import DeliveryContext, ReplyEnvelope
from agent_py_agent.agent.delivery.registry import ChannelAdapterRegistry
from agent_py_agent.agent.delivery.service import DeliveryService
from agent_py_agent.agent.gateway_parts import daemon_metadata


class _Crash(BaseException):
    pass


# LLM: 模拟 provider 对传入稳定键的真实折叠；不可从展示正文猜消息身份，否则共身份变异会被夹具掩盖。
# 类用途: 在发送前或接受后崩溃，保留跨 worker 的外部效果供恢复断言。
class _Provider:
    provider_delivery_queryable = False
    provider_idempotency_window_seconds = 0.0

    def __init__(self, store, idempotent=True):
        self.store = store
        self.provider_idempotent_delivery = idempotent
        self.stage = ""
        self.attempts = []
        self.messages = {}
        self.records = []
        self.require_marker = False

    def send(self, record, text):
        self.records.append(record)
        marker = getattr(record, "dispatch", {})
        if self.require_marker:
            assert marker.get("state") == "dispatch-started"
            assert self.store.pending()[0] == record
            assert marker["claim_epoch"] == record.claim_epoch
            assert marker["owner"] == record.claim_owner
        key = marker.get("message_key") or _gateway_delivery_key(
            message_id=record.message_id, request_id=record.stable_id,
            phase="final", progress_cursor=record.progress_cursor,
        )
        self.attempts.append(key)
        if self.stage == "before_accept":
            raise _Crash()
        visible_key = key if self.provider_idempotent_delivery else f"{key}:{len(self.attempts)}"
        self.messages.setdefault(visible_key, text)
        if self.stage == "after_accept":
            raise _Crash()
        return True


class _QueryableProvider(_Provider):
    provider_delivery_queryable = True

    def query_delivery(self, key):
        return any(attempt == key for attempt in self.attempts) and bool(self.messages)


@pytest.fixture
def world(monkeypatch):
    state = {"now": 1000.0, "live": True}
    monkeypatch.setattr(delivery, "time", SimpleNamespace(time=lambda: state["now"]))
    monkeypatch.setattr(daemon_metadata, "build_process_identity", lambda: {
        "host_id": "fixture-host", "pid": os.getpid(), "start_time": "fixture-start",
    })
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: state["live"])
    monkeypatch.setattr(daemon_metadata, "process_host_id", lambda: "fixture-host")
    return state


# LLM: 每次构建原store/worker模拟重启，provider保留真实去重效果；进度用例须先冻结final未就绪事实，不能绕过final优先门。
# 函数用途: 使用既有 worker 入口领取、发送及写回执，不手造状态文件。
def _worker(root, provider, owner="first", *, progress_pending=False):
    store = GatewayReplyDeliveryStore(root)
    provider.store = store
    worker = GatewayReplyDeliveryWorker(
        store, poll_response=lambda record: (None if progress_pending and record.progress_cursor < 3 else "最终回复"),
        deliver_response=provider.send,
        lease=GatewayClaimLeaseConfig(owner=owner, ttl_seconds=5),
    )
    return worker


def _enqueue(worker):
    worker.enqueue(PendingGatewayReply("req-resume", "fixture", "user", "message"))


def _crash(worker, provider, stage):
    provider.stage = stage
    with pytest.raises(_Crash):
        worker.run_once()
    provider.stage = ""


def test_dispatch_is_durable_before_provider_io(tmp_path, world):
    provider = _Provider(None)
    provider.require_marker = True
    worker = _worker(tmp_path, provider)
    _enqueue(worker)
    assert worker.run_once() == 1
    assert len(provider.messages) == 1
    receipt = worker.store.terminal_receipt("req-resume")
    assert receipt["disposition"] == "sent"
    assert receipt["message_sequence"] == "final"
    assert receipt["claim_epoch"] == 1


@pytest.mark.parametrize("stage", ["before_accept", "after_accept"])
@pytest.mark.parametrize("live", [True, None])
def test_expired_dispatch_never_takes_over_live_or_unverifiable_owner(tmp_path, world, stage, live):
    provider = _Provider(None)
    first = _worker(tmp_path, provider)
    _enqueue(first)
    _crash(first, provider, stage)
    world.update(now=1010.0, live=live)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 0
    assert len(provider.attempts) == 1
    assert second.store.pending()[0].claim_epoch == 1


@pytest.mark.parametrize("stage", ["before_accept", "after_accept"])
def test_dead_dispatch_replays_same_provider_key_once(tmp_path, world, stage):
    provider = _Provider(None)
    first = _worker(tmp_path, provider)
    _enqueue(first)
    _crash(first, provider, stage)
    marker = getattr(first.store.pending()[0], "dispatch", {})
    assert marker.get("message_sequence") == "final"
    assert marker.get("payload_sha256")
    world.update(now=1010.0, live=False)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 1
    assert len(provider.messages) == 1
    assert provider.attempts[0] == provider.attempts[1]
    assert second.store.terminal_receipt("req-resume")["claim_epoch"] == 2


@pytest.mark.parametrize(("minutes", "again"), [(1, True), (49, True), (51, False)])
def test_a_host_message_cut_off_in_flight_goes_out_again_with_the_same_key(tmp_path, world, minutes, again):
    """发送途中进程没了：不等租约到期，50 分钟内用同一投递键把同一内容再发一次；过了就不再发。"""
    registry = ChannelAdapterRegistry()
    registry.register_adapter("feishu", SimpleNamespace(
        provider_idempotent_delivery=True, send_message=lambda *_: True,
        provider_idempotency_window_seconds=FeishuAdapter.provider_idempotency_window_seconds))
    keys = []

    def deliver(send):
        def dispatch():
            keys.append(store.pending()[0].dispatch["message_key"])
            return send()
        store = GatewayReplyDeliveryStore(tmp_path)
        return deliver_host_envelope(
            DeliveryService(registry), store,
            DeliveryContext("feishu", "ou_fixture", mode="proactive", idempotency_key="background-wake:wake-1"),
            ReplyEnvelope(content="该开会了。"), send_prepared=dispatch)

    def crash():
        raise _Crash()

    with pytest.raises(_Crash):
        deliver(crash)
    world.update(now=1000.0 + minutes * 60, live=False)
    receipt = deliver(lambda: SimpleNamespace(delivery_status="sent"))
    assert receipt.delivery_status == ("sent" if again else "unknown")
    assert len(keys) == (2 if again else 1) and len(set(keys)) == 1


def test_a_host_message_cut_off_by_a_full_disk_goes_out_without_a_restart(tmp_path, world, monkeypatch):
    """12-22 实测：提醒的“正在外发”刚写成磁盘就满了；网关还活着，没有人接手，这条提醒一次也没发，直到重启。"""
    registry = ChannelAdapterRegistry()
    registry.register_adapter("feishu", SimpleNamespace(
        provider_idempotent_delivery=True, send_message=lambda *_: True,
        provider_idempotency_window_seconds=FeishuAdapter.provider_idempotency_window_seconds))
    service, store = DeliveryService(registry), GatewayReplyDeliveryStore(tmp_path)
    write, full, sent = delivery._atomic_write_json, [], []

    def disk(path, payload):
        if full:
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(path, payload)

    def deliver(send):
        return deliver_host_envelope(
            service, store,
            DeliveryContext("feishu", "ou_fixture", mode="proactive", idempotency_key="background-wake:wake-1"),
            ReplyEnvelope(content="该开会了。"), send_prepared=send).delivery_status

    def disk_fills_up_now():
        full.append(True)
        raise OSError(errno.ENOSPC, "No space left on device")

    def send():
        sent.append(store.pending()[0].dispatch["message_key"])
        return SimpleNamespace(delivery_status="sent")

    monkeypatch.setattr(delivery, "_atomic_write_json", disk)
    with pytest.raises(OSError):
        deliver(disk_fills_up_now)
    full.clear()
    for _ in range(4):
        world["now"] += 30
        status = deliver(send)
    assert (status, len(sent)) == ("sent", 1)


@pytest.mark.parametrize("stage", ["before_accept", "after_accept"])
def test_dead_non_queryable_dispatch_is_unknown_without_resend(tmp_path, world, stage):
    provider = _Provider(None, idempotent=False)
    first = _worker(tmp_path, provider)
    _enqueue(first)
    _crash(first, provider, stage)
    world.update(now=1010.0, live=False)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 0
    assert len(provider.attempts) == 1
    assert second.store.terminal_receipt("req-resume")["disposition"] == "unknown"
    assert second.run_once() == 0
    assert second.store.pending() == []


def test_receipt_write_failure_keeps_dispatch_for_cold_recovery(tmp_path, world, monkeypatch):
    provider = _Provider(None, idempotent=False)
    first = _worker(tmp_path, provider)
    _enqueue(first)

    def disk_failed(*args, **kwargs):
        raise OSError("fixture receipt disk failure")

    monkeypatch.setattr(first.store, "mark_terminal_claimed", disk_failed)
    assert first.run_once() == 0
    world.update(now=1010.0, live=False)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 0
    assert len(provider.messages) == 1
    assert second.store.terminal_receipt("req-resume")["disposition"] == "unknown"


def test_dispatch_write_failure_has_zero_external_effect_then_sends_once(tmp_path, world, monkeypatch):
    provider = _Provider(None)
    worker = _worker(tmp_path, provider)
    _enqueue(worker)
    write = delivery._atomic_write_json

    def before_dispatch(path, payload):
        if payload.get("dispatch"):
            raise _Crash()
        return write(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(delivery, "_atomic_write_json", before_dispatch)
        with pytest.raises(_Crash):
            worker.run_once()
    assert provider.attempts == []
    world.update(now=1010.0, live=False)
    assert _worker(tmp_path, provider, "second").run_once() == 1
    assert len(provider.messages) == 1


@pytest.mark.parametrize("still_full_for", (0, 3))
def test_a_reply_cut_off_by_a_full_disk_goes_out_without_a_restart(tmp_path, world, monkeypatch, still_full_for):
    """12-22 实测：外发意图刚写下磁盘就满了，发送和“可以重发”都没写成；空间恢复后这条答复一直等到重启才会再发。"""
    provider = _Provider(None)
    worker = _worker(tmp_path, provider)
    _enqueue(worker)
    write, full = delivery._atomic_write_json, []

    def disk(path, payload):
        if full:
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(path, payload)

    monkeypatch.setattr(delivery, "_atomic_write_json", disk)
    sent = provider.send

    def disk_fills_up_now(record, text):
        full.append(True)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(worker, "_deliver_response", disk_fills_up_now)
    assert worker.run_once() == 0
    monkeypatch.setattr(worker, "_deliver_response", sent)
    for _ in range(still_full_for):
        world["now"] += 1
        assert worker.run_once() == 0
    full.clear()
    for _ in range(4):
        world["now"] += 2
        worker.run_once()
    assert len(provider.messages) == 1, "原进程还活着，别的进程不会接手，只能由它自己补上"
    assert worker.store.terminal_receipt("req-resume")["disposition"] == "sent"


@pytest.mark.parametrize("nth", range(1, 5))
def test_a_reply_whose_index_row_was_not_written_goes_out_once_without_a_restart(tmp_path, world, monkeypatch, nth):
    """12-22 实测：“正在外发”已经写成，紧跟着的索引那一行碰上磁盘满；整次写入被当成没写，这条答复一次也没发，直到重启。"""
    provider = _Provider(None)
    worker = _worker(tmp_path, provider)
    _enqueue(worker)
    settle, calls = worker.store._settle_pending, []

    def disk_full_once(*args):
        calls.append(args)
        if len(calls) == nth:
            raise sqlite3.OperationalError("database or disk is full")
        settle(*args)

    monkeypatch.setattr(worker.store, "_settle_pending", disk_full_once)
    for _ in range(4):
        worker.run_once()
        world["now"] += 10
    assert len(calls) > nth
    assert len(provider.attempts) == 1
    assert worker.store.terminal_receipt("req-resume")["disposition"] == "sent"
    assert worker.store.pending() == []


def test_old_epoch_receipt_cannot_overwrite_new_unknown(tmp_path, world):
    provider = _Provider(None, idempotent=False)
    first = _worker(tmp_path, provider)
    _enqueue(first)
    _crash(first, provider, "after_accept")
    old_record = provider.records[-1]
    world.update(now=1010.0, live=False)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 0
    before = second.store.terminal_receipt("req-resume")
    assert first._record_sent(old_record) is False
    assert second.store.terminal_receipt("req-resume") == before
    assert before["disposition"] == "unknown"


def test_progress_and_final_have_distinct_durable_message_identities(tmp_path, world):
    provider = _Provider(None)
    provider.require_marker = True
    worker = _worker(tmp_path, provider, progress_pending=True)
    worker._poll_progress = lambda record: (["进度"] if record.progress_cursor == 0 else [], 3)
    worker._deliver_progress = provider.send
    _enqueue(worker)
    assert worker.run_once() == 0
    assert worker.store.pending()[0].progress_cursor == 3
    assert worker.run_once() == 1
    assert list(provider.messages.values()) == ["进度", "最终回复"]
    identities = [record.dispatch["message_sequence"] for record in provider.records]
    assert identities == ["progress:0", "final"]
    assert len(set(provider.attempts)) == 2
    assert worker.run_once() == 0


def test_provider_idempotency_window_expiry_becomes_unknown(tmp_path, world):
    provider = _Provider(None)
    provider.provider_idempotency_window_seconds = 3600.0
    first = _worker(tmp_path, provider)
    _enqueue(first)
    _crash(first, provider, "after_accept")
    world.update(now=4601.0, live=False)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 0
    assert len(provider.attempts) == 1
    assert second.store.terminal_receipt("req-resume")["disposition"] == "unknown"


def test_read_only_query_can_confirm_sent_without_replay(tmp_path, world):
    provider = _QueryableProvider(None, idempotent=False)
    first = _worker(tmp_path, provider)
    _enqueue(first)
    _crash(first, provider, "after_accept")
    world.update(now=1010.0, live=False)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 1
    assert len(provider.attempts) == 1
    assert second.store.terminal_receipt("req-resume")["disposition"] == "sent"


def test_permission_error_is_not_owner_death(tmp_path, world, monkeypatch):
    provider = _Provider(None)
    first = _worker(tmp_path, provider)
    _enqueue(first)
    _crash(first, provider, "after_accept")
    world.update(now=1010.0, live=False)

    def denied(_pid, _signal):
        raise PermissionError("fixture process inaccessible")

    monkeypatch.setattr(delivery.os, "kill", denied)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 0
    assert len(provider.attempts) == 1


def test_channel_recovery_capabilities_are_explicit_and_windowed():
    assert getattr(BaseChannelAdapter, "provider_idempotent_delivery", None) is False
    assert getattr(BaseChannelAdapter, "provider_delivery_queryable", None) is False
    assert FeishuAdapter.provider_idempotent_delivery is True
    assert getattr(FeishuAdapter, "provider_delivery_queryable", None) is False
    # 飞书的去重窗是一小时；重发在 50 分钟时就停。
    assert getattr(FeishuAdapter, "provider_idempotency_window_seconds", None) == 3000.0


@pytest.mark.parametrize("stage", ["before_accept", "after_accept"])
def test_progress_crash_recovery_keeps_final_independent(tmp_path, world, stage):
    provider = _Provider(None)
    first = _worker(tmp_path, provider, progress_pending=True)
    first._poll_progress = lambda record: (["进度"] if record.progress_cursor == 0 else [], 3)
    first._deliver_progress = provider.send
    _enqueue(first)
    _crash(first, provider, stage)
    assert first.store.pending()[0].dispatch["message_sequence"] == "progress:0"
    world.update(now=1010.0, live=False)
    second = _worker(tmp_path, provider, "second", progress_pending=True)
    second._poll_progress = first._poll_progress
    second._deliver_progress = provider.send
    assert second.run_once() == 0
    assert second.store.pending()[0].progress_cursor == 3
    assert second.run_once() == 1
    assert list(provider.messages.values()) == ["进度", "最终回复"]
    assert provider.attempts[0] == provider.attempts[1]
    assert provider.attempts[-1] != provider.attempts[0]
    assert second.store.terminal_receipt("req-resume")["message_sequence"] == "final"


@pytest.mark.parametrize("now", [999.0, 4600.0])
def test_clock_reversal_or_exact_window_boundary_never_replays(tmp_path, world, now):
    provider = _Provider(None)
    provider.provider_idempotency_window_seconds = 3600.0
    first = _worker(tmp_path, provider)
    _enqueue(first)
    _crash(first, provider, "after_accept")
    # 仅推进认领到期事实；回拨时旧 expiry 尚未到，仍须禁止第二次外发。
    world.update(now=now, live=False)
    second = _worker(tmp_path, provider, "second")
    assert second.run_once() == 0
    assert len(provider.attempts) == 1
    if now >= 1005.0:
        assert second.store.terminal_receipt("req-resume")["disposition"] == "unknown"


# LLM: schema 7 的新标记损坏时整条记录必须被拒绝；丢标记会被当成“未外发”而重发已开始的外发。
# 函数用途: 直接构造损坏的 dispatch 标记，钉住 _validated_dispatch 的 fail-closed 拒绝。
def _claimed_record():
    return PendingGatewayReply(
        "req-corrupt", "fixture", "user", "message", claim_owner="x", claim_epoch=5,
    )


@pytest.mark.parametrize("dispatch", [
    {"state": "bogus"},
    {"state": "dispatch-started", "claim_epoch": 0, "owner": "x", "message_key": "k",
     "message_sequence": "final", "payload_sha256": "0" * 64},
    {"state": "dispatch-started", "claim_epoch": 1, "owner": "x", "message_key": "k",
     "message_sequence": "final", "payload_sha256": "not-a-64-hex-digest"},
])
def test_corrupt_dispatch_marker_is_rejected_not_treated_unsent(dispatch):
    with pytest.raises(ValueError):
        replace(_claimed_record(), dispatch=dict(dispatch))


def test_valid_dispatch_marker_roundtrips():
    marker = {"state": "dispatch-started", "claim_epoch": 1, "owner": "x", "message_key": "k",
              "message_sequence": "final", "payload_sha256": "0" * 64}
    updated = replace(_claimed_record(), dispatch=marker)
    assert updated.dispatch["state"] == "dispatch-started"
