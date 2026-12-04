"""飞书私聊原入站记录在锁定、重启、解锁及持久化失败之间的运行时合同。"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import feishu, ingress
from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.adapter.feishu_unlock_queue import FeishuUnlockQueue
from agent_py_agent.agent.adapter.ingress import GatewayIngressAdvance, build_gateway_ingress_record
from agent_py_agent.agent.adapter.manager import ChannelManager
from agent_py_agent.agent.adapter.protocol import FeishuEventDisposition, IncomingMessage
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY

USER = "ou_owner"
CHAT = "oc_original_private"
PASSWORD = "SyntheticPassword123"


def _event(message_id, *, user_id=USER, chat_id=CHAT, text="原始私聊内容"):
    return {"header": {"event_type": "im.message.receive_v1"}, "event": {
        "sender": {"sender_type": "user", "sender_id": {"open_id": user_id}},
        "message": {"chat_type": "p2p", "chat_id": chat_id, "message_id": message_id,
                    "message_type": "text", "content": json.dumps({"text": text})},
    }}


def _channel(tmp_path, *, durable=True):
    home = tmp_path / "home"
    adapter = FeishuAdapter(config={"my_agent_home": str(home)})
    manager = ChannelManager(delivery_state_dir=tmp_path / "delivery" if durable else None)
    manager._inbound_media_agent = SimpleNamespace(
        config=SimpleNamespace(gateway_per_user_owner_scoping=True), home_paths=SimpleNamespace(root=home),
    )
    manager.register_adapter(adapter)
    adapter.on_message(manager.route_message)
    return adapter, manager, manager._delivery_worker.store


def _record_existing_lock(adapter, user=USER):
    assert adapter._unlock.set_password(user, PASSWORD, login_username="owner_user")[0]
    adapter._unlock.store.record_activity(user, now=time.time() - 4 * 60 * 60)


def test_queue_keeps_exact_head_and_capacity_until_accepted():
    queue = FeishuUnlockQueue(per_user_cap=2, total_cap=2)
    messages = [IncomingMessage(channel="feishu", user_id=USER, content=f"content-{i}", message_id=f"m{i}",
                                conversation_id=CHAT) for i in range(3)]
    first, second, third = messages
    assert queue.enqueue_locked(first) == "added" and queue.enqueue_if_pending(second) == "added"
    assert queue.begin_drain(USER) is True
    assert queue.next_for_drain(USER) is first and queue.depth(USER) == 2
    assert queue.enqueue_if_pending(third) == "full"
    assert queue.enqueue_if_pending(first) == "duplicate" and queue.was_resumed(first) is False
    queue.complete(first)
    assert queue.depth(USER) == 1 and queue.was_resumed(first) is True
    assert queue.next_for_drain(USER) is second
    queue.complete(second)
    assert queue.next_for_drain(USER) is None and queue.is_draining(USER) is False


def test_committed_rows_survive_restart_and_cannot_dispatch_before_exact_unlock(tmp_path, monkeypatch):
    adapter, _, store = _channel(tmp_path)
    _record_existing_lock(adapter)
    cards = []

    def provider(_adapter, actor, _card, *, idempotency_key):
        cards.append((actor, idempotency_key, [row.state for row in store.records()]))
        return {"message_id": "om_password", "chat_id": CHAT}

    monkeypatch.setattr(feishu, "_send_feishu_control_card", provider)
    for message_id in ("om_first", "om_second", "om_first"):
        result = adapter._handle_feishu_event(_event(message_id))
        assert (result.status, result.effect_outcome) == ("accepted", "committed")
    assert len(cards) == 1 and cards[0][0] == USER and cards[0][2] == ["pending_auth"]
    original = store.records()
    assert [row.provider_message_id for row in original] == ["om_first", "om_second"]
    assert not store.due(time.time()) and not store.pending()
    assert store.claim(original[0], owner="probe", now=time.time(), ttl=10) is None
    assert adapter.stop(timeout=1).status == "exited"

    adapter, manager, store = _channel(tmp_path)
    worker = manager._delivery_worker
    prepared, submitted = [], []
    monkeypatch.setattr(worker, "_prepare_payload", lambda row: prepared.append(row) or {"prompt": row.content})
    monkeypatch.setattr(worker, "_submit_payload", lambda row: submitted.append(row.provider_message_id) or {})
    monkeypatch.setattr(worker, "_advance_submission", lambda row: GatewayIngressAdvance("completed"))
    assert worker.run_once() == 0 and not prepared
    assert store.records() == original
    assert adapter._unlock.set_password("ou_other", PASSWORD, login_username="other_user")[0]
    assert not adapter._resume_pending_unlock_messages("ou_other")
    assert not adapter._unlock.unlock(USER, "wrong-password")
    assert not adapter._resume_pending_unlock_messages(USER)
    assert adapter._unlock.unlock(USER, PASSWORD)
    assert adapter._resume_pending_unlock_messages(USER)
    assert not adapter._resume_pending_unlock_messages(USER)
    assert worker.run_once() == 2
    assert [(row.channel, row.user_id, row.conversation_id) for row in prepared] == [("feishu", USER, CHAT)] * 2
    assert submitted == ["om_first", "om_second"]
    assert [row.ingress_id for row in store.records()] == [row.ingress_id for row in original]
    assert [row.state for row in store.records()] == ["completed", "completed"]
    assert adapter._handle_feishu_event(_event("om_first")).status == "accepted"
    assert not worker.run_once() and submitted == ["om_first", "om_second"]


def test_card_failure_preserves_receipt_and_new_event_reuses_delivery_identity(tmp_path, monkeypatch):
    adapter, _, store = _channel(tmp_path)
    attempts = []

    def provider(_adapter, _actor, _card, *, idempotency_key):
        attempts.append(idempotency_key)
        return {} if len(attempts) == 1 else {"message_id": "om_card", "chat_id": CHAT}

    monkeypatch.setattr(feishu, "_send_feishu_control_card", provider)
    failed = adapter._handle_feishu_event(_event("om_card_failed"))
    assert (failed.status, failed.reason_code, failed.effect_outcome) == (
        "retryable", "FEISHU_UNLOCK_CARD_SEND_FAILED", "committed",
    )
    original = store.records()[0]
    assert original.state == "pending_auth" and REQUEST_OWNER_KEY not in original.metadata
    restarted, _, store = _channel(tmp_path)
    assert restarted._handle_feishu_event(_event("om_activity_new_id")).status == "accepted"
    assert restarted._handle_feishu_event(_event("om_card_failed")).status == "accepted"
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert [row.provider_message_id for row in store.records()] == ["om_card_failed", "om_activity_new_id"]
    assert not store.due(time.time())


def test_restart_retries_card_in_one_background_slot_without_another_event(tmp_path, monkeypatch):
    adapter, _, store = _channel(tmp_path)
    attempts = []
    sending, release, ordinary_prepared = threading.Event(), threading.Event(), threading.Event()

    def provider(_adapter, actor, _card, *, idempotency_key, require_active=None):
        attempts.append((actor, idempotency_key, threading.current_thread().name))
        if len(attempts) == 1:
            return {}
        assert require_active is not None
        require_active()
        sending.set()
        assert release.wait(5)
        return {"message_id": "om_retry_card", "chat_id": CHAT}

    monkeypatch.setattr(feishu, "_send_feishu_control_card", provider)
    result = adapter._handle_feishu_event(_event("om_background_card"))
    assert (result.reason_code, result.effect_outcome) == ("FEISHU_UNLOCK_CARD_SEND_FAILED", "committed")
    original = store.records()[0]
    with adapter._unlock.store._connect() as conn:
        payload = json.loads(conn.execute(
            "SELECT card_actor_json FROM private_chat_locks WHERE user_id=?", (USER,),
        ).fetchone()[0])
        payload["next_delivery_at"] = 0
        conn.execute("UPDATE private_chat_locks SET card_actor_json=? WHERE user_id=?", (json.dumps(payload), USER))
    adapter.stop(timeout=1)

    restarted, manager, store = _channel(tmp_path)
    worker = manager._delivery_worker
    worker._poll_interval = 0.05
    manager._lifecycle_started = True
    prepared_ids = []

    def prepare(row):
        prepared_ids.append(row.provider_message_id)
        ordinary_prepared.set()
        return {"prompt": row.content}

    monkeypatch.setattr(worker, "_prepare_payload", prepare)
    monkeypatch.setattr(worker, "_submit_payload", lambda _row: {})
    monkeypatch.setattr(worker, "_advance_submission", lambda _row: GatewayIngressAdvance("completed"))
    worker.start()
    try:
        assert sending.wait(5)
        worker.enqueue(build_gateway_ingress_record(
            channel="other", user_id="other", conversation_id="other", provider_message_id="ordinary",
            content="另一通道正常运行", metadata={}, timestamp=0,
        ))
        assert ordinary_prepared.wait(5)
        assert prepared_ids == ["ordinary"]
        assert store.pending_auth("feishu", USER, limit=1) == [original]
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with restarted._unlock.store._connect() as conn:
                delivered = conn.execute(
                    "SELECT card_message_id FROM private_chat_locks WHERE user_id=?", (USER,),
                ).fetchone()[0]
            if delivered:
                break
            time.sleep(0.01)
        assert delivered == "om_retry_card"
        manager._retry_feishu_pending_auth_card(original, lambda: True)
        assert len(attempts) == 2 and attempts[0][:2] == attempts[1][:2]
        assert attempts[1][2] == "gateway-im-auth-card"
        assert store.pending_auth("feishu", USER, limit=1) == [original]
    finally:
        release.set()
        manager.stop_all()


def test_partial_auth_projection_refuses_fresh_unlocked_message_before_older_pending(tmp_path, monkeypatch):
    adapter, _, store = _channel(tmp_path)
    monkeypatch.setattr(adapter, "_send_password_card", lambda *_, **__: True)
    assert adapter._handle_feishu_event(_event("om_older")).status == "accepted"
    assert adapter._unlock.set_password(USER, PASSWORD, login_username="owner_user")[0]
    assert not adapter._resume_pending_unlock_messages("ou_unrelated")
    path = store._index.path
    store.close()
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)

    adapter, _, store = _channel(tmp_path)
    blocked = adapter._handle_feishu_event(_event("om_next"))
    assert (blocked.status, blocked.reason_code, blocked.effect_outcome) == (
        "retryable", "FEISHU_UNLOCK_STORE_UNAVAILABLE", "not_started",
    )
    assert adapter._handle_feishu_event(_event("om_older")).status == "accepted"
    assert [row.provider_message_id for row in store.records()] == ["om_older"]
    assert not store.due(time.time())
    # 原生目录游标分开读取条目块和 EOF。只有第二次维护核实 EOF 后，覆盖才完整。
    store.maintenance()
    store.maintenance()
    assert adapter._handle_feishu_event(_event("om_next")).status == "accepted"
    assert [(row.provider_message_id, row.state) for row in store.records()] == [
        ("om_older", "prepared"), ("om_next", "prepared"),
    ]


def test_failed_promotion_keeps_fifo_and_recovery_retries_without_redelivery(tmp_path, monkeypatch):
    adapter, manager, store = _channel(tmp_path)
    monkeypatch.setattr(adapter, "_send_password_card", lambda *_, **__: True)
    for message_id in ("om_first", "om_second"):
        assert adapter._handle_feishu_event(_event(message_id)).status == "accepted"
    assert adapter._unlock.set_password(USER, PASSWORD, login_username="owner_user")[0]
    real_write = ingress._write_private_json
    writes = []

    def write(path, payload):
        if payload["state"] == "prepared":
            writes.append(payload["provider_message_id"])
            if len(writes) == 1:
                raise OSError("模拟解锁后原子替换前失败")
        return real_write(path, payload)

    monkeypatch.setattr(ingress, "_write_private_json", write)
    assert not adapter._resume_pending_unlock_messages(USER)
    assert [row.state for row in store.records()] == ["pending_auth", "pending_auth"]
    manager._recover_feishu_pending_auth()
    assert writes == ["om_first", "om_first", "om_second"]
    assert [row.state for row in store.records()] == ["prepared", "prepared"]
    assert all(row.metadata[REQUEST_OWNER_KEY]["owner_id"] == USER for row in store.records())


def test_first_delivery_after_directory_sync_failure_requires_durable_duplicate_repair(tmp_path, monkeypatch):
    adapter, _, store = _channel(tmp_path)
    original_sync = ingress._sync_ingress_directory
    cards = []
    monkeypatch.setattr(adapter, "_send_password_card", lambda *_, **__: cards.append(True) or True)

    def fail(_directory):
        raise OSError("模拟原子替换成功后父目录同步失败")

    monkeypatch.setattr(ingress, "_sync_ingress_directory", fail)
    for _ in range(2):
        assert adapter._handle_feishu_event(_event("om_sync")).status == "retryable"
    assert not cards and not store.due(time.time())
    assert store.records()[0].state == "pending_auth"
    monkeypatch.setattr(ingress, "_sync_ingress_directory", original_sync)
    assert adapter._handle_feishu_event(_event("om_sync")).status == "accepted"
    assert cards == [True] and len(store.records()) == 1


def test_pending_auth_expiry_reclaims_capacity_and_preserves_replay_receipt(tmp_path):
    _, manager, store = _channel(tmp_path)
    now = time.time()
    cutoff = now - ingress._TERMINAL_RETENTION_SECONDS

    def build(message_id, created_at, *, state=ingress.INGRESS_PENDING_AUTH, metadata=None):
        return build_gateway_ingress_record(
            channel="feishu", user_id=USER, conversation_id=CHAT, provider_message_id=message_id,
            content="原始私聊内容", metadata=metadata or {}, timestamp=created_at, now=created_at, state=state,
        )

    expired = build("om_expired", cutoff - 1)
    boundary = build("om_boundary", cutoff)
    fresh = build("om_fresh", now)
    limits = (2, 2)
    assert store.put_if_absent(expired, auth_limits=limits) == (expired, True, False)
    assert store.put_if_absent(boundary, auth_limits=limits) == (boundary, True, False)
    assert store.put_if_absent(fresh, auth_limits=limits) == (None, False, False)

    store.prune_terminal_records(now=now)
    by_id = {row.ingress_id: row for row in store.records()}
    receipt = by_id[expired.ingress_id]
    assert receipt.state == "completed" and receipt.auth_expired
    assert receipt.canonical_payload_digest == expired.canonical_payload_digest
    assert by_id[boundary.ingress_id] == boundary
    assert store.put_if_absent(fresh, auth_limits=limits) == (fresh, True, False)
    assert not store.due(now)
    assert store.claim(receipt, owner="probe", now=now, ttl=10) is None

    store.close()
    _, _, reopened = _channel(tmp_path)
    assert reopened.put_if_absent(expired, auth_limits=limits) == (receipt, False, False)
    owner = manager._gateway_ingress_owner(IncomingMessage(
        channel="feishu", user_id=USER, conversation_id=CHAT, message_id="om_expired", content=expired.content,
    ))
    authenticated_replay = build("om_expired", now, state="prepared", metadata=owner)
    assert reopened.put_if_absent(authenticated_replay) == (receipt, False, False)
    assert not reopened.release_pending_auth(expired, owner)
    assert not reopened.due(now)


def test_pending_auth_expiry_and_release_recheck_canonical_record_under_lock(tmp_path, monkeypatch):
    _, manager, store = _channel(tmp_path)
    now = time.time()
    msg = IncomingMessage(
        channel="feishu", user_id=USER, conversation_id=CHAT, message_id="om_auth_race", content="待认证正文",
    )
    owner = manager._gateway_ingress_owner(msg)
    older = build_gateway_ingress_record(
        channel=msg.channel, user_id=msg.user_id, conversation_id=msg.conversation_id,
        provider_message_id="om_stale_release", content=msg.content, metadata={}, timestamp=now,
        now=now - ingress._TERMINAL_RETENTION_SECONDS - 1, state=ingress.INGRESS_PENDING_AUTH,
    )
    fresh = build_gateway_ingress_record(
        channel=msg.channel, user_id=msg.user_id, conversation_id=msg.conversation_id,
        provider_message_id=msg.message_id, content=msg.content, metadata={}, timestamp=now,
        now=now - ingress._TERMINAL_RETENTION_SECONDS / 2, state=ingress.INGRESS_PENDING_AUTH,
    )
    for record in (older, fresh):
        assert store.put_if_absent(record, auth_limits=(2, 2))[1]
    assert store.pending_auth(msg.channel, msg.user_id, limit=1) == [fresh]
    assert not store.release_pending_auth(older, owner)

    expiry_candidates = store._index.expired_auth_keys

    def query_then_promote(cutoff):
        keys = expiry_candidates(cutoff)
        assert keys == [fresh.ingress_id]
        assert store.release_pending_auth(fresh, owner)
        return keys

    monkeypatch.setattr(store._index, "expired_auth_keys", query_then_promote)
    store.prune_terminal_records(now=now + ingress._TERMINAL_RETENTION_SECONDS / 2 + 1)
    by_id = {row.ingress_id: row for row in store.records()}
    assert by_id[older.ingress_id].auth_expired
    assert by_id[fresh.ingress_id].state == "prepared"
    assert not by_id[fresh.ingress_id].auth_expired
    assert [row.ingress_id for row in store.due(time.time())] == [fresh.ingress_id]
    assert store.put_if_absent(fresh, auth_limits=(2, 2)) == (by_id[fresh.ingress_id], False, False)


def test_pending_auth_expiry_isolates_corrupt_cursor_and_record_path(tmp_path, monkeypatch):
    _, _, store = _channel(tmp_path)
    now = time.time()
    cutoff = now - ingress._TERMINAL_RETENTION_SECONDS
    stale = [build_gateway_ingress_record(
        channel="feishu", user_id=USER, conversation_id=CHAT, provider_message_id=f"om_expiry_{i}",
        content="原始私聊内容", metadata={}, timestamp=0, now=cutoff - 2 + i, state=ingress.INGRESS_PENDING_AUTH,
    ) for i in range(2)]
    for record in stale:
        assert store.put_if_absent(record, auth_limits=(2, 2))[1]
    store._index.set("auth_expiry_cursor", "{broken-json")
    real_lock = ingress.locked_json_path
    blocked_path = store._record_path(stale[0].ingress_id)

    def lock(path):
        if path == blocked_path:
            raise PermissionError("模拟单条入站锁不可用")
        return real_lock(path)

    with monkeypatch.context() as blocked:
        blocked.setattr(ingress, "locked_json_path", lock)
        store.prune_terminal_records(now=now)
    remaining, receipt = store.records()
    assert remaining == stale[0]
    assert receipt.ingress_id == stale[1].ingress_id and receipt.auth_expired
    store.prune_terminal_records(now=now)
    store.prune_terminal_records(now=now)
    assert all(record.auth_expired for record in store.records())


def test_expired_private_message_cannot_reach_direct_consumer_on_replay(tmp_path, monkeypatch):
    adapter, _, store = _channel(tmp_path)
    monkeypatch.setattr(adapter, "_send_password_card", lambda *_args, **_kwargs: True)
    original = _event("om_expired_direct", text="/panel")
    assert adapter._handle_feishu_event(original).status == "accepted"
    store.prune_terminal_records(now=time.time() + ingress._TERMINAL_RETENTION_SECONDS + 1)
    assert store.records()[0].auth_expired
    assert adapter._unlock.set_password(USER, PASSWORD, login_username="owner_user")[0]
    assert store.pending_auth("feishu", USER, limit=1) == []

    calls = []
    monkeypatch.setattr("agent_py_agent.agent.adapter.feishu_agent_panel.handle_panel_command_event",
                        lambda _adapter, msg: calls.append(msg.message_id) or FeishuEventDisposition("accepted"))
    replay = adapter._handle_feishu_event(original)
    assert (replay.status, replay.reason_code) == ("ignored", "FEISHU_UNLOCK_QUEUE_EXPIRED")
    assert adapter._handle_feishu_event(_event("om_current_direct", text="/panel")).status == "accepted"
    assert calls == ["om_current_direct"]
    assert len(store.records()) == 1


def test_frozen_owner_cannot_move_and_conflicting_provider_identity_cannot_replace_row(tmp_path, monkeypatch):
    adapter, manager, store = _channel(tmp_path)
    _record_existing_lock(adapter)
    monkeypatch.setattr(adapter, "_send_password_card", lambda *_, **__: True)
    assert adapter._handle_feishu_event(_event("om_bound")).status == "accepted"
    original = store.records()[0]
    assert original.metadata[REQUEST_OWNER_KEY]["owner_id"] == USER
    conflict = adapter._handle_feishu_event(_event("om_bound", user_id="ou_other", chat_id="oc_other"))
    assert (conflict.status, conflict.reason_code) == ("ignored", "FEISHU_UNLOCK_IDENTITY_CONFLICT")
    assert store.records() == [original]
    assert adapter._unlock.unlock(USER, PASSWORD)
    manager._inbound_media_agent.config.gateway_per_user_owner_scoping = False
    assert not adapter._resume_pending_unlock_messages(USER)
    assert store.records() == [original]
    manager._inbound_media_agent.config.gateway_per_user_owner_scoping = True
    assert adapter._resume_pending_unlock_messages(USER)
    assert store.records()[0].metadata == original.metadata


@pytest.mark.parametrize("managed", [False, True])
def test_locked_transport_fails_closed_without_durable_store(tmp_path, monkeypatch, managed):
    if managed:
        adapter, _, store = _channel(tmp_path, durable=False)
    else:
        adapter = FeishuAdapter(config={"my_agent_home": str(tmp_path / "home")})
        store = None
    sent = []
    monkeypatch.setattr(adapter, "_send_password_card", lambda *_, **__: sent.append(True) or True)
    result = adapter._handle_feishu_event(_event("om_no_durability"))
    assert (result.status, result.reason_code, result.effect_outcome) == (
        "retryable", "FEISHU_UNLOCK_STORE_UNAVAILABLE", "not_started",
    )
    assert not sent and (store is None or not store.records())


def test_sensitive_command_never_enters_pending_auth_or_conflict_log(tmp_path, monkeypatch):
    adapter, _, store = _channel(tmp_path)
    monkeypatch.setattr(adapter, "_send_password_card", lambda *_, **__: True)
    assert adapter._handle_feishu_event(_event("om_same")).status == "accepted"
    result = adapter._handle_feishu_event(_event("om_same", text=f"/admin {PASSWORD}"))
    assert result.status == "ignored"
    assert not store.quarantine_records() and len(store.records()) == 1
    assert PASSWORD not in repr(store.records())
