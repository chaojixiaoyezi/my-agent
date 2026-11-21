"""通道调度、只读投影与飞书回执的隔离回归。"""

import hashlib
import json
import threading
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    PendingGatewayReply,
)
from agent_py_agent.agent.adapter.feishu_crypto import (
    FeishuSignParts,
    FeishuWebhookDecodeRequest,
    commit_webhook_replay,
    compute_signature,
    is_committed_webhook_replay,
    verify_and_decode_webhook,
)
from agent_py_agent.agent.adapter.feishu_replay_guard import FeishuReplayGuard
from agent_py_agent.agent.adapter.ingress import (
    GatewayAdapterDeliveryWorker,
    GatewayIngressAdvance,
    GatewayIngressStore,
    build_gateway_ingress_record,
)
from agent_py_agent.agent.conversation.channels import (
    ChannelAttachment,
    DeliveryContext,
    ReplyEnvelope,
)
from agent_py_agent.agent.delivery.attachment_content import VerifiedAttachmentContent
from agent_py_agent.agent.delivery.registry import (
    ChannelAdapterRegistry,
    ChannelCapabilities,
    ComponentDeliveryState,
    component_delivery_scope,
)
from agent_py_agent.agent.delivery.service import DeliveryService


@contextmanager
def _receiver(monkeypatch, receive):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            result = receive(self.path, payload, self.headers)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(feishu, "_FEIHSU_API_BASE", f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


def _adapter(monkeypatch):
    adapter = feishu.FeishuAdapter({"feishu_session_lock_enabled": False})
    monkeypatch.setattr(adapter, "_get_tenant_access_token", lambda: "fixture")
    return adapter


def test_signed_event_can_retry_before_durable_acceptance():
    payload = b'{"event":{"message":{"message_id":"om_probe"}}}'
    guard = FeishuReplayGuard()
    signature = compute_signature(FeishuSignParts("1000", "fixture", "key", payload))
    request = FeishuWebhookDecodeRequest(payload, encrypt_key="key", timestamp="1000", nonce="fixture",
        signature=signature, now=1000, replay_guard=guard, defer_replay_commit=True)
    assert verify_and_decode_webhook(request) is not None
    assert is_committed_webhook_replay(request) is False
    assert len(guard) == 0
    assert verify_and_decode_webhook(request) is not None
    assert commit_webhook_replay(request)
    assert verify_and_decode_webhook(request) is None
    assert verify_and_decode_webhook(replace(request, allow_known_replay=True)) is not None
    assert is_committed_webhook_replay(request) is True
    assert not commit_webhook_replay(request)
    assert is_committed_webhook_replay(replace(request, now=1301)) is None
    assert verify_and_decode_webhook(replace(request, signature="x", allow_known_replay=True)) is None


def test_fragment_lost_ack_reuses_uuid_and_resumes_only_unconfirmed(monkeypatch):
    adapter = _adapter(monkeypatch)
    fragments = ("第一段", "第二段", "第三段")
    submitted = []
    receiver_messages = {}

    def receive(path, payload, _headers):
        assert path == "/im/v1/messages/om_anchor/reply"
        body = json.loads(payload)
        key = body["uuid"]
        first_seen = key not in receiver_messages
        submitted.append(key)
        identity = receiver_messages.setdefault(key, f"om_{len(receiver_messages)}")
        data = {} if first_seen and identity == "om_1" else {"message_id": identity}
        return {"code": 0, "data": data}

    durable_receipts = ()
    def persist(receipts):
        nonlocal durable_receipts
        durable_receipts = receipts

    def send():
        with component_delivery_scope(ComponentDeliveryState(durable_receipts, persist=persist)):
            return adapter.reply_message("om_anchor", "", "operation-v1", require_fragment_receipts=True,
                                         fragments=fragments)

    keys = [feishu.feishu_reply_fragment_uuid("operation-v1", i) for i in range(3)]
    with _receiver(monkeypatch, receive):
        assert not send()
        assert submitted == keys[:2]
        assert durable_receipts[-1]["phase"] == "unknown"
        dispatch_at = durable_receipts[-1]["first_dispatch_at"]
        assert send()
    assert submitted == [keys[0], keys[1], keys[1], keys[2]]
    assert list(receiver_messages) == keys
    assert [row["provider_message_id"] for row in durable_receipts] == ["om_0", "om_1", "om_2"]
    assert durable_receipts[1]["first_dispatch_at"] == dispatch_at


def test_multipart_streams_the_preflight_snapshot(monkeypatch, tmp_path):
    adapter = _adapter(monkeypatch)
    source = tmp_path / "result.bin"
    blob = b"frozen" * 90_000
    source.write_bytes(blob)
    attachment = ChannelAttachment("a", str(source), source.name, "binary",
        hashlib.sha256(blob).hexdigest(), len(blob), str(tmp_path))
    transport = []

    def receive(path, payload, headers):
        if path.endswith("/files"):
            transport.append((payload, headers["Content-Type"]))
            assert headers.get("Transfer-Encoding") is None
            return {"code": 0, "data": {"file_key": "file_fixture"}}
        source.write_bytes(b"changed")
        return {"code": 0, "data": {"message_id": "om_delivered"}}

    def no_full_materialization(_):
        pytest.fail("飞书正式附件不能读成单块 bytes")

    monkeypatch.setattr(VerifiedAttachmentContent, "content", property(no_full_materialization))
    registry = ChannelAdapterRegistry()
    registry.register_adapter("feishu", adapter, capabilities=ChannelCapabilities(
        text=True, proactive=True, files=True, frozen_attachment_content=True))
    with _receiver(monkeypatch, receive):
        receipt = DeliveryService(registry).deliver(
            DeliveryContext(channel="feishu", target="oc_fixture", mode="proactive"),
            ReplyEnvelope("说明", (attachment,)),
        )
    assert receipt.delivery_status == "sent"
    body, content_type = transport[0]
    assert b'filename="result.bin"' in body and blob in body and b"changed" not in body
    boundary = content_type.split("boundary=", 1)[1].encode()
    assert body.endswith(b"\r\n--" + boundary + b"--\r\n")


def test_pending_pages_read_only_and_due_bypasses_deferred(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path)
    delayed = PendingGatewayReply("delay", "feishu", "ou_fixture", "om_1", created_at=1, next_delivery_at=99)
    ready = PendingGatewayReply("ready", "feishu", "ou_fixture", "om_2", created_at=2)
    for row in (delayed, ready):
        store.put_if_absent(row)
    assert store.pending(limit=1) == [delayed]
    assert store.pending(limit=1, after=(1, "delay")) == [ready]
    assert store.due(5) == [ready]
    path = store._pending_path("ready")
    original = path.read_bytes()
    store.mark_sent(ready)
    path.write_bytes(original)
    store._begin_pending(path.stem)
    before = {str(item.relative_to(tmp_path)): item.stat().st_mtime_ns for item in tmp_path.rglob("*")}
    assert store.pending() == [delayed]
    assert {str(item.relative_to(tmp_path)): item.stat().st_mtime_ns for item in tmp_path.rglob("*")} == before
    store.maintain_pending()
    assert store.was_sent("ready") and not path.exists()


def test_blocked_media_does_not_hold_stop_other_lane_or_final_reply(tmp_path):
    media_entered = threading.Event()
    release_media = threading.Event()
    stop_submitted = threading.Event()
    sibling_submitted = threading.Event()
    reply_sent = threading.Event()
    later_submitted = threading.Event()
    ordered = []

    def prepare(record):
        if record.provider_message_id == "slow":
            media_entered.set()
            assert release_media.wait(15)
        return {"prompt": record.content}

    def submit(record):
        if record.provider_message_id == "stop":
            stop_submitted.set()
        elif record.provider_message_id == "parallel":
            sibling_submitted.set()
        else:
            ordered.append(record.provider_message_id)
            if record.provider_message_id == "later":
                later_submitted.set()
        return {"ok": True}

    def deliver(*_):
        reply_sent.set()
        return True

    reply = GatewayReplyDeliveryWorker(GatewayReplyDeliveryStore(tmp_path), poll_response=lambda _: "final",
                                       deliver_response=deliver, poll_interval=.02)
    worker = GatewayAdapterDeliveryWorker(GatewayIngressStore(tmp_path), reply_worker=reply,
        prepare_payload=prepare, submit_payload=submit,
        advance_submission=lambda _: GatewayIngressAdvance("completed"), handoff_reply=lambda _: None,
        poll_interval=.02)

    def enqueue(message_id, content, scope):
        worker.enqueue(build_gateway_ingress_record(channel="feishu", user_id="ou_fixture",
            conversation_id=scope, provider_message_id=message_id, content=content, metadata={}, timestamp=0))

    enqueue("slow", "需要附件", "oc_main")
    worker.start()
    try:
        assert media_entered.wait(8)
        enqueue("later", "同一会话的下一条", "oc_main")
        enqueue("stop", "/stop", "oc_main")
        enqueue("parallel", "其它会话", "oc_second")
        reply.enqueue(PendingGatewayReply("request", "feishu", "ou_fixture", "om_reply"))
        assert stop_submitted.wait(8)
        assert sibling_submitted.wait(8)
        assert reply_sent.wait(8)
        assert ordered == []
        release_media.set()
        assert later_submitted.wait(8)
        assert ordered == ["slow", "later"]
    finally:
        release_media.set()
        worker.stop()


def test_expired_fragment_requires_reconciliation_without_contacting_provider(monkeypatch):
    adapter = _adapter(monkeypatch)
    original = {
        "component_id": "text:0",
        "message_key": feishu.feishu_reply_fragment_uuid("operation", 0),
        "first_dispatch_at": 1,
        "phase": "unknown",
        "effect_outcome": "unknown",
        "payload_sha256": hashlib.sha256(b"frozen").hexdigest(),
    }
    state = ComponentDeliveryState((original,), persist=lambda _: None)

    def forbidden(*_, **__):
        pytest.fail("过期不确定分片不能再次调用发送")

    monkeypatch.setattr(feishu, "_feishu_msg_api", forbidden)
    with component_delivery_scope(state):
        assert not adapter.reply_message("om_anchor", "frozen", "operation", require_fragment_receipts=True)
    assert state.snapshot()[0]["first_dispatch_at"] == 1
    assert state.snapshot()[0]["phase"] == "unknown"


def test_owner_byte_reservation_releases_after_attempt(monkeypatch, tmp_path):
    from agent_py_agent.agent.delivery import service

    class Adapter:
        supports_frozen_attachment_content = True
        sent = 0

        def send_message(self, *_):
            self.sent += 1
            assert deliver(attachment).error_code == "CHANNEL_ATTACHMENT_BUDGET_EXHAUSTED"
            return True

        def send_attachment_content(self, *_args, **_kwargs):
            return True

    adapter = Adapter()
    registry = ChannelAdapterRegistry()
    registry.register_adapter("feishu", adapter, capabilities=ChannelCapabilities(
        text=True, proactive=True, files=True, frozen_attachment_content=True))
    delivery = DeliveryService(registry)
    source = tmp_path / "sealed.bin"
    source.write_bytes(b"data")
    attachment = ChannelAttachment("a", str(source), source.name, "binary",
        hashlib.sha256(b"data").hexdigest(), 4, str(tmp_path))
    monkeypatch.setattr(service, "_ATTACHMENT_OWNER_BYTES", 4)

    def deliver(item):
        return delivery.deliver(
            DeliveryContext(channel="feishu", target="oc_fixture", mode="proactive"),
            ReplyEnvelope("说明", (item,)),
        )

    assert deliver(attachment).delivery_status == "sent"
    assert deliver(attachment).delivery_status == "sent"
    assert adapter.sent == 2


def test_ingress_pending_does_not_settle_existing_write_intent(tmp_path):
    store = GatewayIngressStore(tmp_path)
    row = build_gateway_ingress_record(channel="feishu", user_id="ou_fixture", conversation_id="oc_fixture",
        provider_message_id="om_probe", content="消息", metadata={}, timestamp=0)
    store.put_if_absent(row)
    store._index.begin(row.ingress_id)
    with store._index.connect() as db:
        db.execute("DELETE FROM ingress WHERE ingress_id = ?", (row.ingress_id,))
    assert store.pending() == []
    with store._index.connect() as db:
        assert db.execute("SELECT ingress_id FROM intents").fetchall() == [(row.ingress_id,)]
    store.maintenance()
    assert store.pending() == [row]


def test_sqlite_maintenance_runs_after_writes_only_from_background(monkeypatch, tmp_path):
    from agent_py_agent.agent.gateway_parts import recovery_pending_index

    ingress = GatewayIngressStore(tmp_path / "input")
    outgoing = GatewayReplyDeliveryStore(tmp_path / "output")
    calls = []
    original = recovery_pending_index.maintain_private_projection

    def observe(db):
        assert not db.in_transaction
        calls.append(db.execute("PRAGMA database_list").fetchone()[2])
        return original(db)

    monkeypatch.setattr(recovery_pending_index, "maintain_private_projection", observe)
    ingress._index_storage_due_at = 0.0
    outgoing._pending_storage_due_at = 0.0
    incoming = build_gateway_ingress_record(channel="feishu", user_id="ou_fixture", conversation_id="oc_fixture",
        provider_message_id="om_probe", content="消息", metadata={}, timestamp=0)
    reply = PendingGatewayReply("ready", "feishu", "ou_fixture", "om_probe", created_at=1)
    ingress.put_if_absent(incoming)
    outgoing.put_if_absent(reply)
    assert ingress.pending() == [incoming]
    assert outgoing.pending() == [reply]
    assert calls == []

    ingress.maintenance()
    outgoing.maintain_pending()
    assert calls == [str(ingress._index.path), str(outgoing.root / "pending.sqlite3")]
    ingress.maintenance()
    outgoing.maintain_pending()
    assert len(calls) == 2
