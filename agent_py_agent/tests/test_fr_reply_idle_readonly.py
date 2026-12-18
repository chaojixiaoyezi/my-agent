"""An ordinary pending reply does not borrow a writer or commit unrelated sweep state."""
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.adapter.delivery import (
    GatewayClaimLeaseConfig,
    GatewayControlReceiptResult,
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    GatewayReplyReceiptCallbacks,
    PendingGatewayReply,
    read_shared_host_discard_summary,
)
from agent_py_agent.agent.adapter.progress_draft import GatewayProgressBatch
from agent_py_agent.agent.gateway_parts.recovery_pending_index import projection_write_token


@pytest.mark.parametrize("channel,user", [("local", "main"), ("feishu", "ou_fixture")])
@pytest.mark.parametrize("unavailable", (False, True))
@pytest.mark.parametrize("kind,field", [
    ("request_result", "response"), ("request_result", "progress"),
    ("input_receipt", "input"), ("control_receipt", "control"),
])
def test_idle_poll_has_no_writer_lease_or_native_commit(tmp_path, channel, user, unavailable, kind, field):
    store = GatewayReplyDeliveryStore(tmp_path / "gateway" / "channel-delivery")
    polls = []

    def observe(stream, record, result):
        if stream == field:
            polls.append(record.request_id)
            if unavailable:
                raise OSError("fixture not ready")
        return result

    def not_delivered(*_):
        pytest.fail("unchanged reply cannot be delivered")

    worker = GatewayReplyDeliveryWorker(store,
        poll_response=lambda row: observe("response", row, None),
        poll_progress=lambda row: observe("progress", row, GatewayProgressBatch((), 0)),
        receipt_callbacks=GatewayReplyReceiptCallbacks(
            poll_input=lambda row: observe("input", row, "pending"),
            poll_control=lambda row: observe("control", row, GatewayControlReceiptResult("executing", "unknown"))),
        deliver_response=not_delivered, deliver_progress=not_delivered, lease=GatewayClaimLeaseConfig(owner="fixture"))
    controls = {"operation_id": "fixture-operation", "receipt_id": "fixture-operation",
                "control_kind": "steer"} if kind == "control_receipt" else {}
    current, created = worker.enqueue(PendingGatewayReply(
        "fixture-turn", channel, user, "fixture-message", conversation_id="fixture-chat", watch_kind=kind, **controls))
    assert created
    path = store.root / "pending.sqlite3"
    info = path.stat()
    identity = info.st_dev, info.st_ino
    token = projection_write_token(identity)
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)) as observer:
            version = observer.execute("PRAGMA data_version").fetchone()
            cookie = observer.execute("SELECT legacy,cookie FROM migration").fetchone()
            for _ in range(5):
                assert worker.run_once() == 0
            assert polls == [current.request_id] * 5 and store.pending() == [current]
            # data_version catches a real commit even when WAL leaves the main file mtime alone.
            # The product token separately catches writer leases which do not commit a row.
            observations = (
                observer.execute("PRAGMA data_version").fetchone() == version,
                observer.execute("SELECT legacy,cookie FROM migration").fetchone() == cookie,
                projection_write_token(identity) is token,
            )
            assert observations == (True, True, True)
    finally:
        store.close()


@pytest.mark.parametrize("work", ["existing_host", "unseeded_audit"])
def test_independent_shared_census_still_finishes_and_survives_reopen(tmp_path, work):
    root = tmp_path / "gateway" / "channel-delivery"
    store = GatewayReplyDeliveryStore(root)
    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: None,
        deliver_response=lambda *_: pytest.fail("census must not send"), lease=GatewayClaimLeaseConfig(owner="fixture"))
    store.put_if_absent(PendingGatewayReply("fixture-ordinary", "local", "main", "fixture-message"))
    if work == "existing_host":
        # First poll has only ordinary work; adding a host row must wake the existing sweep on its very next turn.
        assert worker.run_once() == 0
        store.put_if_absent(PendingGatewayReply("host-delivery:fixture", "feishu", "ou_fixture",
            "fixture-message", watch_kind="host_delivery"))
    else:
        # Move only this store's original maintenance deadline, not SQLite time or any global clock.
        store._pending_storage_due_at = 0.0
    try:
        for _ in range(32):
            assert worker.run_once() == 0
            summary = read_shared_host_discard_summary(root / "pending.sqlite3")
            if summary["state"] == "last_complete_sweep":
                break
        assert summary["state"] == "last_complete_sweep"
        assert sum(summary["by_reason"].values()) == 0
        assert len(store.pending()) == (2 if work == "existing_host" else 1)
    finally:
        store.close()
    assert read_shared_host_discard_summary(root / "pending.sqlite3") == summary
