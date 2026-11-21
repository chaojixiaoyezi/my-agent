"""规模回复分片随 owner 提交落账，队列代次约束每次分片状态变更。"""

from __future__ import annotations

import hashlib
import json
from functools import partial

from .delivery.registry import ComponentDeliveryState, ComponentReceipt, component_delivery_scope


class _OutboxReceipts(ComponentDeliveryState):
    def __init__(self, receipts, persist):
        super().__init__(receipts, persist=persist)
        self._dispatching = False

    def before_send(self, receipt, provider):
        self._dispatching = True
        try:
            return super().before_send(receipt, provider)
        finally:
            self._dispatching = False

    def save(self, receipt: ComponentReceipt) -> ComponentReceipt:
        previous = self.receipts[receipt.component_id]
        self.persist(previous, receipt, dispatching=self._dispatching)
        self.receipts[receipt.component_id] = receipt
        return receipt


class ScaleReplyOutbox:
    def __init__(self, backend):
        self._backend = backend

    @staticmethod
    def assert_claim(conn, delivery):
        from sqlalchemy import text

        from .queue_worker import LostDeliveryLease

        claimed = conn.execute(text(
            "SELECT id FROM ingress_messages WHERE id=:id AND status='claimed' "
            "AND claim_token=:epoch AND lease_until > EXTRACT(EPOCH FROM clock_timestamp()) * 1000 "
            "FOR UPDATE"
        ), {"id": delivery.message_id, "epoch": delivery.claim_epoch}).scalar_one_or_none()
        if claimed is None:
            raise LostDeliveryLease("REPLY_CLAIM_EXPIRED: 当前代次已失效，停止发布，由后续认领核对出站记录")

    def event_key(self, delivery):
        from sqlalchemy import text

        with self._backend.connect() as conn:
            return conn.execute(text("SELECT dedup_key FROM ingress_messages WHERE id=:id"),
                                {"id": delivery.message_id}).scalar_one()

    @staticmethod
    def stage(conn, delivery, base_key, response, tokens, *, reconcile_reason=None, provider_receipt=None):
        from sqlalchemy import text

        from .adapter.feishu import feishu_reply_fragment_uuid
        from .adapter.feishu_render import split_message

        fragments = split_message(response)
        if not fragments:
            raise ValueError("REPLY_FRAGMENTS_EMPTY: 未登记或发送回复，请检查 Gateway 响应")
        receipt_json = (json.dumps(provider_receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                                   allow_nan=False) if provider_receipt is not None else None)
        conn.execute(text(
            "INSERT INTO ingress_reply_outbox "
            "(message_id, fragment_index, payload, idempotency_key, status, token_count, "
            "last_error, provider_usage_receipt) "
            "VALUES (:id, :index, :payload, :key, :status, :tokens, :reason, :provider_receipt)"
        ), [
            {"id": delivery.message_id, "index": index, "payload": fragment,
             "key": feishu_reply_fragment_uuid(base_key, index), "tokens": tokens,
             "status": "reconcile" if reconcile_reason else "pending", "reason": reconcile_reason,
             "provider_receipt": receipt_json if index == 0 else None}
            for index, fragment in enumerate(fragments)
        ])

    def hold_for_reconciliation(
        self, delivery, base_key, response, tokens, *, require_active, reason_code, provider_receipt=None,
    ):
        require_active()
        with self._backend.begin() as conn:
            self.assert_claim(conn, delivery)
            require_active()
            self.stage(conn, delivery, base_key, response, tokens,
                       reconcile_reason=reason_code, provider_receipt=provider_receipt)

    def load(self, delivery):
        from sqlalchemy import text

        with self._backend.connect() as conn:
            return conn.execute(text(
                "SELECT fragment_index, payload, idempotency_key, status, first_attempt_at, "
                "provider_message_id, provider_code, token_count, provider_usage_receipt "
                "FROM ingress_reply_outbox WHERE message_id=:id ORDER BY fragment_index"
            ), {"id": delivery.message_id}).mappings().all()

    def send(self, delivery, adapter, message, base_key, rows, require_active):
        from .queue_worker import DeliveryAck

        if all(row["status"] == "confirmed" for row in rows):
            return DeliveryAck.CONFIRMED
        if any(row["status"] == "reconcile" for row in rows):
            return DeliveryAck.RECONCILE
        fragments = tuple(row["payload"] for row in rows)
        receipts = []
        for row in rows:
            status = row["status"]
            receipts.append(ComponentReceipt(
                component_id=f"text:{row['fragment_index']}",
                message_key=row["idempotency_key"],
                first_dispatch_at=(
                    None if row["first_attempt_at"] is None else row["first_attempt_at"] / 1000
                ),
                phase={"pending": "accepted", "confirmed": "send_confirmed"}.get(status, status),
                effect_outcome={"confirmed": "confirmed", "unknown": "unknown"}.get(status, "not_started"),
                provider_message_id=row["provider_message_id"],
                provider_code=row["provider_code"],
                payload_sha256=hashlib.sha256(row["payload"].encode("utf-8")).hexdigest(),
            ))
        with component_delivery_scope(_OutboxReceipts(
            receipts, partial(self._persist, delivery, require_active, adapter),
        )):
            require_active()
            adapter.reply_message(
                message.message_id, "", idempotency_key=base_key, require_fragment_receipts=True,
                require_active=require_active, fragments=fragments,
            )
        return self.recovery_ack(delivery)

    def recovery_ack(self, delivery):
        from .queue_worker import DeliveryAck

        rows = self.load(delivery)
        if rows and all(row["status"] == "confirmed" for row in rows):
            return DeliveryAck.CONFIRMED
        if any(row["status"] == "reconcile" for row in rows):
            return DeliveryAck.RECONCILE
        if any(row["status"] in {"unknown", "confirmed"} for row in rows):
            return DeliveryAck.UNKNOWN
        return DeliveryAck.RETRY

    def _persist(self, delivery, require_active, adapter, previous, receipt, *, dispatching):
        from sqlalchemy import text

        from .delivery.registry import provider_replay_allowed

        status = receipt.phase
        if status == "send_confirmed":
            status = "confirmed" if receipt.provider_message_id else "unknown"
        if (status == "unknown" and previous.first_dispatch_at is not None
                and not provider_replay_allowed(adapter, receipt)):
            status = "reconcile"
        diagnostic = {
            "reconcile": "REPLY_PROVIDER_WINDOW_EXPIRED",
            "unknown": "REPLY_PROVIDER_CONFIRMATION_PENDING",
            "retryable_failed": "REPLY_PROVIDER_RETRYABLE_FAILURE",
        }.get(status)
        started = None if receipt.first_dispatch_at is None else int(receipt.first_dispatch_at * 1000)
        window = float(getattr(adapter, "provider_idempotency_window_seconds", 0) or 0)
        deadline = None if started is None else started + max(0, int(window * 1000))
        require_active()
        with self._backend.begin() as conn:
            self.assert_claim(conn, delivery)
            require_active()
            conn.execute(text(
                "UPDATE ingress_reply_outbox SET status=:status, "
                "first_attempt_at=COALESCE(first_attempt_at, :started), "
                "reconcile_until=COALESCE(reconcile_until, :deadline), "
                "attempts=attempts+:increment, claim_token=:epoch, "
                "provider_message_id=:provider_id, provider_code=:provider_code, last_error=:diagnostic, "
                "finalized_at=CASE WHEN :confirmed "
                "THEN CAST(EXTRACT(EPOCH FROM clock_timestamp()) * 1000 AS BIGINT) ELSE NULL END "
                "WHERE message_id=:id AND fragment_index=:index AND status<>'confirmed'"
            ), {
                "id": delivery.message_id, "index": int(receipt.component_id.removeprefix("text:")),
                "epoch": delivery.claim_epoch, "status": status, "confirmed": status == "confirmed",
                "started": started, "deadline": deadline,
                "increment": int(dispatching and status == "unknown"),
                "provider_id": receipt.provider_message_id, "provider_code": receipt.provider_code,
                "diagnostic": diagnostic,
            })


def reply_key(message, event_key: str) -> str:
    identity = ("scale-reply-v1", event_key, message.tenant, message.conversation_id, message.message_id)
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()
