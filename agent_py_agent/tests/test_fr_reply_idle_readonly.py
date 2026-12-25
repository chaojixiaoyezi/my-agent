"""An ordinary pending reply does not borrow a writer or commit unrelated sweep state."""
import hashlib
import sqlite3
from contextlib import closing, contextmanager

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
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists


@pytest.mark.parametrize("channel,user", [("local", "main"), ("feishu", "ou_fixture")])
@pytest.mark.parametrize("unavailable", (False, True))
@pytest.mark.parametrize("kind,field", [
    ("request_result", "response"), ("request_result", "progress"),
    ("input_receipt", "input"), ("control_receipt", "control"),
])
def test_idle_poll_has_no_writer_lease_or_native_commit(tmp_path, monkeypatch, channel, user, unavailable, kind, field):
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
    path = kept_files.db_path_for_root(store.root.parent)
    writers = []
    real_begin = kept_files._begin_write

    def record_begin(conn, db_path, wait_ms, **options):
        if db_path == path:
            writers.append(db_path)
        real_begin(conn, db_path, wait_ms, **options)

    monkeypatch.setattr(kept_files, "_begin_write", record_begin)
    current, created = worker.enqueue(PendingGatewayReply(
        "fixture-turn", channel, user, "fixture-message", conversation_id="fixture-chat", watch_kind=kind, **controls))
    assert created
    assert writers  # 先验证这项观测确实能看见入队写事务。
    writers.clear()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)) as observer:
            version = observer.execute("PRAGMA data_version").fetchone()
            meta_sql = "SELECT key, value FROM ch_delivery_meta ORDER BY key"
            meta = observer.execute(meta_sql).fetchall()
            for _ in range(5):
                assert worker.run_once() == 0
            assert polls == [current.request_id] * 5 and store.pending() == [current]
            # data_version 看其他连接实际提交的变更；BEGIN 探针还看得到未改行的写事务。
            assert observer.execute("PRAGMA data_version").fetchone() == version
            assert observer.execute(meta_sql).fetchall() == meta
            assert writers == []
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


def _expired_kept_read(db_root, scope, *, writable_hint=None):
    return readonly_sqlite_connection(kept_files.db_path_for_root(db_root, scope), blocking=False, deadline=0)


def _expire_one_read(monkeypatch, owner, name, index, *, nth=1):
    native = getattr(owner, name)
    visited = []

    def projection(path, **options):
        if path == index and options.get("read_only"):
            visited.append(options.copy())
            if len(visited) == nth:
                # Exercise the real reader's structured deadline result, without host IO load or a service.
                return readonly_sqlite_connection(path, blocking=False, deadline=0)
        return native(path, **options)

    monkeypatch.setattr(owner, name, staticmethod(projection) if isinstance(owner, type) else projection)
    return visited


@pytest.mark.parametrize("channel,user", [("local", "main"), ("feishu", "ou_fixture")])
@pytest.mark.parametrize("stage", ["pending_maintenance", "after_delivery"])
def test_optional_read_deadline_preserves_ready_delivery_and_its_receipt(tmp_path, monkeypatch, channel, user, stage):
    from agent_py_agent.agent.adapter import host_delivery_settlement
    from agent_py_agent.agent.gateway_parts import daemon_metadata

    root = tmp_path / "gateway" / "channel-delivery"
    store = GatewayReplyDeliveryStore(root)
    calls = []
    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: "ready",
        deliver_response=lambda row, text: calls.append((row.stable_id, text)) or True,
        lease=GatewayClaimLeaseConfig(owner="fixture"))
    row, created = worker.enqueue(PendingGatewayReply("fixture-ready", channel, user, "fixture-message"))
    assert created
    # No process probe, service, registered adapter or provider; wall clock and elapsed clock are independent.
    monkeypatch.setattr(daemon_metadata, "build_process_identity", lambda: {"host_id": "fixture", "pid": 1,
        "start_time": "fixture-start"})
    owner, name = ((store, "maintain_pending") if stage == "pending_maintenance"
                   else (host_delivery_settlement, "advance_shared"))
    native = getattr(owner, name)
    stages, reads = [], []

    def expired(db_root, scope, *, writable_hint=None):
        reads.append(db_root)
        return _expired_kept_read(db_root, scope, writable_hint=writable_hint)

    def observe_stage(*args):
        stages.append(stage)
        with monkeypatch.context() as patch:
            patch.setattr(kept_files, "_borrow_read_connection", expired)
            return native(*args)

    monkeypatch.setattr(owner, name, observe_stage)
    try:
        assert worker.run_once() == 1
        assert stages == [stage] and store.terminal_receipt(row.stable_id)["disposition"] == "sent"
        # 入库后 pending 维护不再需要读写前意图。收尾统计仍读库，超时不应使同一回复重发。
        assert reads == ([root.parent] if stage == "after_delivery" else [])
        assert worker.run_once() == 0
        assert calls == [(row.stable_id, "ready")] and not store.pending()
    finally:
        store.close()


@pytest.mark.parametrize("channel,user", [("local", "main"), ("feishu", "ou_fixture")])
@pytest.mark.parametrize("moment", ["before_open", "before_first_query"])
def test_busy_index_does_not_cost_ready_replies_a_pass(tmp_path, monkeypatch, channel, user, moment):
    """别处关掉本库最后一条连接、把 WAL 并回主库时会独占几毫秒：可选快照放弃本次，已就绪的回复仍在同一拍送出。"""
    from agent_py_agent.agent.adapter import delivery

    store = GatewayReplyDeliveryStore(tmp_path / "gateway" / "channel-delivery")
    index = store.root / "pending.sqlite3"
    sent = []
    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: "ready",
        deliver_response=lambda row, text: sent.append((row.stable_id, text)) or True)
    kept_files.close_connections(tmp_path / "gateway", scope="gateway")
    with kept_files.writable_process_scope(False):
        row, created = worker.enqueue(PendingGatewayReply("fixture-ready", channel, user, "fixture-message"))
        assert created
        native, busy = delivery.private_projection_connection, []

        def close_elsewhere(closer):
            assert closer.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone() == ("exclusive",)
            closer.execute("BEGIN IMMEDIATE")
            busy.append(index)

        @contextmanager
        def projection(path, **options):
            if options.get("blocking") is not False or busy:
                with native(path, **options) as db:
                    yield db
                return
            if "deadline" in options:
                options["deadline"] += 60  # 布景自己花的时间不算进产品那几十毫秒的读预算。
            sqlite_pool.retire_idle_connections(now=float("inf"))
            with closing(sqlite3.connect(index, isolation_level=None)) as closer:
                if moment == "before_open":
                    close_elsewhere(closer)
                with native(path, **options) as db:
                    if moment == "before_first_query":
                        close_elsewhere(closer)
                    yield db

        monkeypatch.setattr(delivery, "private_projection_connection", projection)
        try:
            assert worker.run_once() == 1
            assert busy == [index] and sent == [(row.stable_id, "ready")]
            assert worker.run_once() == 0 and len(sent) == 1 and not store.pending()
        finally:
            store.close()
    sqlite_pool.discard_budgeted_writer(index)


@pytest.mark.parametrize("cut", ["reader", "before_open"])
def test_optional_read_retry_retains_existing_write_intent_until_next_tick(tmp_path, monkeypatch, cut):
    from agent_py_agent.agent.adapter import delivery

    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    kept_files.close_connections(tmp_path, scope="gateway")
    # 只有旧投影有 intents 表；先按真实旧写法布置，再用正常写进程导入。
    with kept_files.writable_process_scope(False):
        row, _ = store.put_if_absent(PendingGatewayReply("fixture-wait", "local", "main", "fixture-message"))
        path = store._pending_path(row.stable_id)
        key = path.stem
        store._begin_pending(key)
        index = store.root / "pending.sqlite3"
        worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: None,
            deliver_response=lambda *_: pytest.fail("pending observation must not deliver"))
        try:
            with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, isolation_level=None)) as db:
                before = db.execute("PRAGMA data_version").fetchone()
                if cut == "reader":
                    visits = _expire_one_read(monkeypatch, delivery, "private_projection_connection", index)
                else:
                    # Simulate preemption immediately after choosing a read budget. The wrapper itself
                    # checks it before entering the typed reader; the next tick sees the original clock.
                    clock = delivery._io_clock
                    visits = []

                    def resumed():
                        visits.append(None)
                        return clock() - 1 if len(visits) == 1 else clock()

                    monkeypatch.setattr(delivery, "_io_clock", resumed)
                assert worker.run_once() == 0 and visits
                assert db.execute("SELECT key FROM intents").fetchall() == [(key,)]
                assert db.execute("PRAGMA data_version").fetchone() == before
                assert worker.run_once() == 0 and not db.execute("SELECT key FROM intents").fetchall()
                assert store.pending() == [row]
                # 再留下一项真实的旧意图：新布局接管时既不能丢这条待发，也不能把它当作已发。
                store._begin_pending(key)
                assert db.execute("SELECT key FROM intents").fetchall() == [(key,)]
                original = path.read_bytes()
        finally:
            store.close()
    sqlite_pool.discard_budgeted_writer(index)
    reopened = GatewayReplyDeliveryStore(store.root)
    try:
        assert reopened.pending() == [row]
        assert kept_bytes(path) == original and not reopened.was_sent(row.stable_id)
        assert kept_files.db_path_for_root(tmp_path).is_file() and not index.exists()
    finally:
        reopened.close()


def test_due_page_read_is_not_optional_maintenance(tmp_path, monkeypatch):
    from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError

    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    row, _ = store.put_if_absent(PendingGatewayReply("fixture-due", "local", "main", "fixture-message"))
    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: None,
        deliver_response=lambda *_: pytest.fail("unobserved work cannot deliver"))

    due = store.due_page

    def expired_due(*args, **options):
        with monkeypatch.context() as patch:
            patch.setattr(kept_files, "_borrow_read_connection", _expired_kept_read)
            return due(*args, **options)

    monkeypatch.setattr(store, "due_page", expired_due)
    try:
        with pytest.raises(ProjectionReadUnavailableError) as error:
            worker.run_once()
        assert error.value.reason == "projection_read_deadline" and store.pending() == [row]
    finally:
        store.close()


@pytest.mark.parametrize("signal", ["unverified", "interrupted"])
def test_optional_read_only_defers_an_identified_budget(monkeypatch, tmp_path, signal):
    from agent_py_agent.agent.adapter import delivery, host_delivery_settlement
    from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError

    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    index = store.root / "pending.sqlite3"
    error = (InterruptedError("fixture stop") if signal == "interrupted" else
             ProjectionReadUnavailableError("fixture observation unavailable", reason="unverified_read", retryable=False))

    def unavailable_legacy(path, **options):
        assert path == index and options.get("read_only")
        raise error

    def unavailable_kept(db_root, scope, *, writable_hint=None):
        assert db_root == tmp_path and scope == "gateway"
        raise error

    try:
        kept_files.close_connections(tmp_path, scope="gateway")
        with kept_files.writable_process_scope(False):
            row, _ = store.put_if_absent(PendingGatewayReply("fixture-wait", "local", "main", "fixture-message"))
            with monkeypatch.context() as patch:
                patch.setattr(delivery, "private_projection_connection", unavailable_legacy)
                with pytest.raises(type(error)) as observed:
                    store.maintain_pending()
            assert observed.value is error and store.pending() == [row]
        # 原先的待核对意图已并入行事务；共用维护现在实际读取的是新库中的清点游标。
        sqlite_pool.discard_budgeted_writer(index)
        assert store.pending() == [row] and not index.exists()
        with monkeypatch.context() as patch:
            patch.setattr(kept_files, "_borrow_read_connection", unavailable_kept)
            with pytest.raises(type(error)) as observed:
                host_delivery_settlement.advance_shared(delivery._HostSettlementIO, store, delivery.time.time())
        assert observed.value is error and store.pending() == [row]
    finally:
        store.close()


def _rejected_host_reply(key, now):
    from agent_py_agent.agent.adapter.manager import _gateway_delivery_key

    stable = "host-delivery:" + key
    digest = hashlib.sha256(b"fixture").hexdigest()
    message_key = _gateway_delivery_key(message_id="", request_id=stable, phase="final")
    first = now - 2
    component = dict(component_id="text:0", message_key=message_key, first_dispatch_at=first,
        phase="recipient_rejected", effect_outcome="not_started", upload_ref=None, provider_message_id=None,
        provider_code=99992351, payload_sha256=digest)
    return PendingGatewayReply(stable, "feishu", "ou_fixture", "", watch_kind="host_delivery",
        created_at=first - 1, progress_draft={"host_payload_sha256": digest}, delivery_attempts=1,
        claim_epoch=1, next_delivery_at=now, dispatch=dict(state="retryable", owner="fixture", claim_epoch=1,
            message_sequence="final", next_cursor=0, payload_sha256=digest, message_key=message_key,
            started_at=first, first_dispatch_at=first, completed_at=now, retry_reason="not_started",
            component_receipts=[component]))


def test_shared_census_reopens_after_last_row_settled_before_first_page_published(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter import delivery
    from agent_py_agent.agent.adapter import host_delivery_settlement as settlement

    root = tmp_path / "gateway" / "channel-delivery"
    store = GatewayReplyDeliveryStore(root)
    index = root / "pending.sqlite3"
    now = delivery.time.time()
    monkeypatch.setattr(delivery.time, "time", lambda: now)
    rows = [_rejected_host_reply(str(i), now) for i in range(4)]

    def worker(current):
        return GatewayReplyDeliveryWorker(current, poll_response=lambda _: None,
            deliver_response=lambda *_: pytest.fail("a host census must not send"))

    for row in rows:
        assert store.put_if_absent(row)[1]
    try:
        def settled_before_cursor(io, directory, cursor, wall, **_):
            assert directory == root
            # A supported local settlement may also finish between discovering the stock and publishing
            # this first page. It uses the normal byte-verified receipt protocol, never a send or an adapter.
            for row in rows:
                for _ in range(12):
                    assert settlement.settle_before_explicit_retry(io, store, row, wall)
                    if store.was_sent(row.stable_id) and not kept_exists(store._pending_path(row.stable_id)):
                        break
                assert store.terminal_receipt(row.stable_id)["reason"] == "DELIVERY_RECIPIENT_REJECTED"
            assert not store.pending()
            raise InterruptedError("fixture stops before first page publication")

        with monkeypatch.context() as patch:
            patch.setattr(settlement, "advance_page", settled_before_cursor)
            with pytest.raises(InterruptedError):
                initial = worker(store)
                for _ in range(24):
                    initial.run_once()
    finally:
        store.close()
    assert read_shared_host_discard_summary(index) == {"state": "not_measured"}
    for _ in range(24):
        reopened = GatewayReplyDeliveryStore(root)
        try:
            assert worker(reopened).run_once() == 0
        finally:
            reopened.close()
        summary = read_shared_host_discard_summary(index)
        if summary["state"] == "last_complete_sweep":
            break
    assert summary == {"state": "last_complete_sweep", "as_of": now, "by_reason": {
        "DELIVERY_RECIPIENT_REJECTED": 4, "DELIVERY_OUTCOME_UNKNOWN_EXPIRED": 0}}
    assert kept_files.db_path_for_root(root.parent).is_file()
    assert all(p.name in {"pending", "sent"} for p in root.glob("*"))


def test_store_without_private_maintenance_clock_can_complete_census(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    store.put_if_absent(PendingGatewayReply("fixture-ordinary", "local", "main", "fixture-message"))

    class AlternateStore:
        def __getattr__(self, name):
            if name == "_pending_storage_tick_seen":
                raise AttributeError(name)
            return getattr(store, name)

    worker = GatewayReplyDeliveryWorker(AlternateStore(), poll_response=lambda _: None,
        deliver_response=lambda *_: pytest.fail("census must not send"))
    try:
        for _ in range(24):
            assert worker.run_once() == 0
            summary = read_shared_host_discard_summary(store.root / "pending.sqlite3")
            if summary["state"] == "last_complete_sweep":
                break
        assert summary["state"] == "last_complete_sweep" and sum(summary["by_reason"].values()) == 0
    finally:
        store.close()


def test_unreadable_host_record_name_is_named_evidence_not_a_bare_true(tmp_path, monkeypatch):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    try:
        assert store.put_if_absent(PendingGatewayReply("fixture-ordinary", "local", "main", "fixture-message"))[1]
        assert store._has_host_delivery_evidence("host-delivery:fixture-none") is False
        with monkeypatch.context() as patch:
            patch.setattr(kept_files, "exists", lambda _path: (_ for _ in ()).throw(PermissionError("fixture pending table refused")))
            assert store._has_host_delivery_evidence("host-delivery:fixture-locked") == "evidence_unreadable"
    finally:
        store.close()


def test_explicit_retry_names_an_unverified_local_settle_and_keeps_the_row(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter import delivery
    from agent_py_agent.agent.adapter import host_delivery_settlement as settlement

    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    now = delivery.time.time()
    row = _rejected_host_reply("refused", now)
    try:
        assert store.put_if_absent(row)[1]

        def refused(*_args, **_kwargs):
            raise PermissionError("fixture pending record refused")

        monkeypatch.setattr(settlement, "_bounded_kept_record", refused)
        assert settlement.settle_before_explicit_retry(
            delivery._HostSettlementIO, store, row, now) == "settle_unverified"
        assert not store.was_sent(row.stable_id) and kept_exists(store._pending_path(row.stable_id))
    finally:
        store.close()
