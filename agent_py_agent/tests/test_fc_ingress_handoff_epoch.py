"""渠道发完占位才返回时，原领取人可能已经失去消息。"""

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
from agent_py_agent.agent.user_space import kept_files


def test_expired_ingress_worker_cannot_publish_or_wake_a_reply(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir()
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(root)
        try:
            _cross_claim_during_placeholder(root / "channel-delivery")
        finally:
            kept_files.close_connections(root, scope="gateway")


def _cross_claim_during_placeholder(spool):
    store = GatewayIngressStore(spool)
    replies = GatewayReplyDeliveryWorker(
        GatewayReplyDeliveryStore(spool), poll_response=lambda row: None, deliver_response=lambda row, text: True)

    def advance(row):
        winner = store.claim(row, owner="next", now=row.claim_expires_at + 1, ttl=60)
        assert winner.claim_epoch == row.claim_epoch + 1
        return GatewayIngressAdvance(state="placeholder_ready", progress_handle="old-card")

    def handoff(row):
        replies.enqueue(PendingGatewayReply(
            request_id=row.submission["request_id"], channel=row.channel, user_id=row.user_id,
            message_id=row.provider_message_id, conversation_id=row.conversation_id,
            progress_handle=row.progress_handle, created_at=row.created_at))

    worker = GatewayAdapterDeliveryWorker(
        store, reply_worker=replies, prepare_payload=lambda row: {"goal": row.content},
        submit_payload=lambda row: {"ok": True, "request_id": "request"},
        advance_submission=advance, handoff_reply=handoff)
    record = build_gateway_ingress_record(
        channel="feishu", user_id="owner", conversation_id="room", provider_message_id="message",
        content="你好", metadata={"owner_id": "owner"}, timestamp=1, now=1)
    assert store.put_if_absent(record)[1]
    assert worker._process_record(record, 10.0) == 0
    assert store._read_record(store._record_path(record.ingress_id)).claim_owner == "next"
    assert replies.store.pending() == []
    assert not replies._wake.is_set()
