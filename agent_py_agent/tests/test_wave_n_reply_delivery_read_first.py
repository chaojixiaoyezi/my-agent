from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import delivery
from agent_py_agent.agent.adapter.delivery import (
    GatewayClaimLeaseConfig,
    GatewayControlReceiptResult,
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    GatewayReplyReceiptCallbacks,
    PendingGatewayReply,
)
from agent_py_agent.agent.adapter.progress_draft import GatewayProgressBatch
from agent_py_agent.agent.delivery.progress import ProgressDeliveryReceipt


@pytest.fixture(params=[("local", "main", ""), ("feishu", "ou_wave_n", "oc_wave_n")])
def reply_case(request, tmp_path, monkeypatch):
    channel, user, conversation = request.param
    store = GatewayReplyDeliveryStore(tmp_path / channel / user / "channel-delivery")
    case = SimpleNamespace(now=1000.0, response=None, progress=GatewayProgressBatch((), 0),
                           input="pending", control=GatewayControlReceiptResult("executing", "unknown"),
                           io=[], polls=[])
    monkeypatch.setattr(delivery.time, "time", lambda: case.now)

    def read(field, record):
        case.polls.append((field, record.claim_owner))
        value = getattr(case, field)
        if isinstance(value, Exception):
            raise value
        return value

    def send(record, text):
        assert store.pending()[0] == record
        assert record.dispatch["state"] == "dispatch-started"
        case.io.append((record.dispatch["message_sequence"], text))
        return True

    case.store = store
    case.worker = GatewayReplyDeliveryWorker(
        store,
        poll_response=lambda record: read("response", record),
        poll_progress=lambda record: read("progress", record),
        deliver_response=send,
        deliver_progress=send,
        receipt_callbacks=GatewayReplyReceiptCallbacks(
            poll_input=lambda record: read("input", record),
            poll_control=lambda record: read("control", record),
        ),
        lease=GatewayClaimLeaseConfig(owner="reply", ttl_seconds=5),
    )
    case.record = PendingGatewayReply("turn", channel, user, "message", conversation_id=conversation)
    store.maintain_pending()
    return case


@pytest.fixture
def durable_io(reply_case, monkeypatch):
    store = reply_case.store
    xact = delivery.private_projection_connection
    fsync = delivery.os.fsync
    statements = []
    syncs = []

    @contextmanager
    def observe_transactions(path, **options):
        with xact(path, **options) as db:
            if path == store.root / "pending.sqlite3" and not options.get("read_only"):
                db.set_trace_callback(statements.append)
            yield db

    def observe_fsync(fd):
        fsync(fd)
        syncs.append(fd)

    with monkeypatch.context() as patches:
        patches.setattr(delivery, "private_projection_connection", observe_transactions)
        patches.setattr(delivery.os, "fsync", observe_fsync)
        yield statements, syncs
    with xact(store.root / "pending.sqlite3") as db:
        db.set_trace_callback(None)


@pytest.mark.parametrize("kind,field", [
    ("request_result", "response"), ("request_result", "progress"),
    ("input_receipt", "input"), ("control_receipt", "control"),
])
@pytest.mark.parametrize("transient_error", [False, True])
def test_unchanged_and_unreadable_reply_polls_do_zero_durable_writes(
    reply_case, durable_io, kind, field, transient_error,
):
    case = reply_case
    if kind == "control_receipt":
        record = replace(case.record, watch_kind=kind, operation_id="operation", receipt_id="operation",
                         control_kind="steer")
    else:
        record = replace(case.record, watch_kind=kind)
    current, _ = case.worker.enqueue(record)
    if transient_error:
        setattr(case, field, OSError("temporary poll failure"))
    statements, syncs = durable_io
    assert "COMMIT" in statements and syncs
    statements.clear()
    syncs.clear()
    index = case.store.root / "pending.sqlite3"
    path = case.store._pending_path(current.stable_id)
    before = index.stat().st_mtime_ns, path.stat().st_mtime_ns, path.stat().st_ino

    for _ in range(5):
        assert case.worker.run_once() == 0
        case.now += 1

    assert len([name for name, owner in case.polls if name == field and not owner]) == 5
    assert case.store.pending() == [current]
    assert case.io == []
    assert "COMMIT" not in statements and syncs == []
    assert (index.stat().st_mtime_ns, path.stat().st_mtime_ns, path.stat().st_ino) == before


def test_progress_and_terminal_acquire_once_and_preserve_idempotency(reply_case, durable_io):
    case = reply_case
    case.worker.enqueue(case.record)
    statements, syncs = durable_io
    statements.clear()
    syncs.clear()
    case.progress = GatewayProgressBatch(("progress",), 1, "stream")
    assert case.worker.run_once() == 0
    assert case.store.pending()[0].progress_cursor == 1
    assert case.store.pending()[0].claim_epoch == 1
    assert "COMMIT" in statements and syncs

    statements.clear()
    syncs.clear()
    case.now += 2
    case.progress = GatewayProgressBatch((), 1, "stream")
    assert case.worker.run_once() == 0
    assert "COMMIT" not in statements and syncs == []

    case.response = "final"
    assert case.worker.run_once() == 1
    assert case.store.terminal_receipt("turn")["claim_epoch"] == 2
    assert "COMMIT" in statements and syncs
    assert case.worker.run_once() == 0
    assert case.worker.enqueue(case.record) == (None, False)
    assert case.io == [("progress:0", "progress"), ("final", "final")]


def test_live_claim_is_skipped_and_expired_claim_is_released_once(reply_case, durable_io):
    case = reply_case
    current, _ = case.worker.enqueue(case.record)
    claimed = case.store.claim(current, owner="other", now=case.now, ttl=5)
    assert claimed is not None
    statements, syncs = durable_io
    statements.clear()
    syncs.clear()
    assert case.worker.run_once() == 0
    assert case.polls == [] and "COMMIT" not in statements and syncs == []

    case.now += 5
    assert case.worker.run_once() == 0
    assert case.store.pending()[0].claim_owner == ""
    assert case.store.pending()[0].claim_epoch == 2
    assert statements.count("COMMIT") == 4 and len(syncs) == 2

    statements.clear()
    syncs.clear()
    assert case.worker.run_once() == 0
    assert "COMMIT" not in statements and syncs == []


def test_reply_read_followed_by_concurrent_claim_cannot_send_stale_snapshot(reply_case, durable_io):
    case = reply_case
    case.worker.enqueue(case.record)

    def read(record):
        assert case.store.claim(record, owner="competing", now=case.now, ttl=10)
        return "ready"

    case.worker._poll_response = read
    statements, syncs = durable_io
    statements.clear()
    syncs.clear()
    assert case.worker.run_once() == 0
    assert case.store.pending()[0].claim_owner == "competing"
    assert statements.count("COMMIT") == 2 and len(syncs) == 1
    assert case.io == []


def test_frozen_progress_retries_when_cursor_has_already_advanced(reply_case, durable_io):
    case = reply_case
    case.worker.enqueue(case.record)
    attempts = []

    def send(record, text):
        attempts.append((record.dispatch["message_sequence"], text))
        return ProgressDeliveryReceipt(
            len(attempts) == 2, message_id="visible" if len(attempts) == 2 else "",
            reconcile_pending=len(attempts) == 1,
        )

    case.worker._deliver_progress = send
    case.progress = GatewayProgressBatch(("frozen progress",), 1, "stream")
    assert case.worker.run_once() == 0
    row = case.store.pending()[0]
    assert row.progress_cursor == 1 and row.progress_draft["reconcile_pending"]
    case.progress = GatewayProgressBatch((), 1, "stream")
    statements, syncs = durable_io
    statements.clear()
    syncs.clear()
    assert case.worker.run_once() == 0
    assert "COMMIT" not in statements and syncs == []

    case.now = row.progress_draft["retry_at"]
    assert case.worker.run_once() == 0
    assert "COMMIT" in statements and syncs
    assert attempts == [("progress:0", "frozen progress"), ("progress:1", "frozen progress")]
    assert case.store.pending()[0].progress_draft["display_message_id"] == "visible"
    assert case.worker.run_once() == 0
    assert len(attempts) == 2


@pytest.mark.parametrize("append_progress", [False, True])
def test_expired_dispatch_is_reconciled_once_while_result_is_unavailable(
    reply_case, durable_io, monkeypatch, append_progress,
):
    case = reply_case

    class SendInterrupted(BaseException):
        pass

    class Provider:
        provider_idempotent_delivery = True
        provider_idempotency_window_seconds = 60.0

        def __init__(self):
            self.accepted = {}
            self.attempts = []

        def send(self, record, text):
            key = record.dispatch["message_key"]
            self.attempts.append(key)
            self.accepted.setdefault(key, text)
            if len(self.attempts) == 1:
                raise SendInterrupted()
            return True

    provider = Provider()
    original_progress = GatewayProgressBatch(("original progress",), 1)
    if append_progress:
        case.worker._deliver_progress = provider.send
        case.progress = original_progress
    else:
        case.worker._deliver_response = provider.send
        case.response = "original final"
    case.worker.enqueue(case.record)
    with pytest.raises(SendInterrupted):
        case.worker.run_once()

    if append_progress:
        case.progress = ([], 0)
        case.response = "final cannot bypass an unresolved progress dispatch"
    else:
        case.response = None
    case.now += 6
    statements, syncs = durable_io
    statements.clear()
    syncs.clear()
    monkeypatch.setattr(delivery, "_dispatch_owner_live", lambda _: None)
    assert case.worker.run_once() == 0
    assert "COMMIT" not in statements and syncs == []

    monkeypatch.setattr(delivery, "_dispatch_owner_live", lambda _: False)
    assert case.worker.run_once() == 0
    row = case.store.pending()[0]
    assert row.claim_epoch == 2
    assert row.claim_owner == "" and row.dispatch["state"] == "retryable"
    assert statements.count("COMMIT") == 4 and len(syncs) == 2
    statements.clear()
    syncs.clear()
    assert case.worker.run_once() == 0
    assert "COMMIT" not in statements and syncs == []
    assert case.store.pending() == [row]

    if append_progress:
        case.progress = original_progress
        case.response = None
        assert case.worker.run_once() == 0
        assert case.store.pending()[0].progress_cursor == 1
        assert not case.store.pending()[0].dispatch
        assert list(provider.accepted.values()) == ["original progress"]
    else:
        case.response = "original final"
        assert case.worker.run_once() == 1
        assert list(provider.accepted.values()) == ["original final"]
        assert case.store.terminal_receipt("turn")["claim_epoch"] == 3
    assert provider.attempts == [row.dispatch["message_key"]] * 2


@pytest.mark.parametrize("legacy_draft", [{"message_id": "legacy-text"}, {"verbose_level": "off"}])
def test_card_step_projection_cannot_wake_legacy_text_draft(reply_case, durable_io, legacy_draft):
    case = reply_case
    current, _ = case.worker.enqueue(replace(case.record, progress_cursor=3, progress_draft=legacy_draft))
    case.progress = GatewayProgressBatch(
        (), 3, render_kind="card", source_revision=9, steps=({"step_id": "existing-step"},),
    )
    statements, syncs = durable_io
    statements.clear()
    syncs.clear()

    for _ in range(3):
        assert case.worker.run_once() == 0
        case.now += 1
    assert case.store.pending() == [current]
    assert "COMMIT" not in statements and syncs == []
    assert case.io == []


@pytest.mark.parametrize("matching_scope", [False, True])
def test_waiting_stop_only_claims_to_discard_a_matching_turn(reply_case, durable_io, matching_scope):
    case = reply_case
    target = case.record if matching_scope else replace(case.record, user_id="different-owner")
    case.worker.enqueue(target)
    case.worker.enqueue(replace(case.record, watch_kind="control_receipt", control_kind="stop",
                                operation_id="operation", receipt_id="operation"))
    case.control = GatewayControlReceiptResult("stop_convergence_pending", "accepted", control_kind="stop")
    statements, syncs = durable_io
    statements.clear()
    syncs.clear()

    assert case.worker.run_once() == 0
    if matching_scope:
        assert case.store.terminal_receipt("turn")["reason"] == "conversation_user_stop"
        assert "COMMIT" in statements and syncs
    else:
        assert case.store.terminal_receipt("turn") is None
        assert "COMMIT" not in statements and syncs == []
    statements.clear()
    syncs.clear()

    for _ in range(3):
        assert case.worker.run_once() == 0
        case.now += 1
    assert "COMMIT" not in statements and syncs == []
    assert case.io == []


@pytest.mark.parametrize("state", ["physical_exit_unconfirmed", "terminal_unknown", "completed"])
def test_unconfirmed_stop_delivers_the_bound_server_conclusion_once(reply_case, state):
    case = reply_case
    record = replace(case.record, watch_kind="control_receipt", control_kind="stop",
                     operation_id="operation", receipt_id="operation")
    case.worker.enqueue(record)
    case.control = GatewayControlReceiptResult("stop_convergence_pending", "unknown", control_kind="stop")
    assert case.worker.run_once() == 0 and not case.io
    case.now += 2
    case.control = GatewayControlReceiptResult(state, "unknown", "原回合的停止结果未能确认。", control_kind="stop")
    assert case.worker.run_once() == 1
    assert case.worker.run_once() == 0 and case.worker.enqueue(record) == (None, False)
    assert case.io == [("final", case.control.message)]
    assert not case.store.pending()


def test_missing_stop_conclusion_explains_the_choice_once(reply_case):
    case = reply_case
    record = replace(case.record, watch_kind="control_receipt", control_kind="stop",
                     operation_id="operation", receipt_id="operation")
    case.worker.enqueue(record)
    case.control = GatewayControlReceiptResult("physical_exit_unconfirmed", "unknown", control_kind="stop")
    assert case.worker.run_once() == 1
    assert case.worker.run_once() == 0 and not case.store.pending()
    (kind, message), = case.io
    assert kind == "final" and "无法确认" in message and "决定是否重新停止" in message
