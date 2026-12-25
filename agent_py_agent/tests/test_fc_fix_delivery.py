"""单一虚构用户的本地收发账；不用飞书服务。"""
import json
import sqlite3
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import host_delivery_settlement as settlement
from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    PendingGatewayReply,
    _HostSettlementIO,
)
from agent_py_agent.agent.adapter.ingress import (
    GatewayAdapterDeliveryWorker,
    GatewayIngressAdvance,
    GatewayIngressStore,
    build_gateway_ingress_record,
)
from agent_py_agent.agent.adapter.ingress_index import INGRESS_STOP_REPLY_PENDING
from agent_py_agent.agent.adapter.lifecycle_records import adapter_lifecycle_records
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_json, put_kept


def test_pending_index_and_single_read_agree_on_saved_records(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    good = PendingGatewayReply("request", "feishu", "owner", "message")
    saved = store._pending_path("archive")
    current = store._pending_path(good.stable_id)
    with kept_files.writable_process_scope():
        put_kept(saved, [])
        put_kept(current, good.to_dict())
        assert store.pending() == [good]
        assert store._read_pending(current) == good
        assert store._read_pending(saved) is None
        assert kept_json(saved) == []
        with kept_files.read_connection(tmp_path) as db:
            assert [tuple(r) for r in db.execute(
                "SELECT value, count(*) FROM ch_delivery_meta WHERE key GLOB 'unreadable_pending:*' GROUP BY value"
            )] == [("expected_object", 1)]


def test_ingress_coverage_tracks_saved_items_until_each_is_indexed(tmp_path):
    root = tmp_path / "channel-delivery"
    store = GatewayIngressStore(root)
    records = [
        build_gateway_ingress_record(channel="feishu", user_id="owner", conversation_id="room",
                                     provider_message_id=key, content="hello", metadata={"owner_id": "owner"}, timestamp=1, now=1)
        for key in ("one", "two")
    ]

    def coverage():
        return adapter_lifecycle_records(root, allowed_owners=frozenset({"owner"}))["coverage"]["state"]

    with kept_files.writable_process_scope():
        for row in records:
            put_kept(root / "ingress" / "records" / (row.ingress_id + ".json"), [])
        store.maintenance()
        assert coverage() == "partial"
        for row, left in zip(records, (1, 0), strict=True):
            put_kept(root / "ingress" / "records" / (row.ingress_id + ".json"), row.to_dict())
            store.maintenance()
            with kept_files.read_connection(tmp_path) as db:
                issues = [tuple(entry) for entry in db.execute(
                    "SELECT value, count(*) FROM gw_ingress_meta WHERE key GLOB 'unindexed:*' GROUP BY value"
                )]
            assert issues == ([("expected_object", left)] if left else [])
            assert coverage() == ("partial" if left else "complete")


def test_half_migrated_ledger_reads_each_family_from_its_own_source(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    row = PendingGatewayReply("request", "feishu", "owner", "message")
    with kept_files.writable_process_scope(False):
        put_kept(store._sent_path(row.stable_id), {"disposition": "sent"})
    with kept_files.writable_process_scope():
        put_kept(store._pending_path(row.stable_id), row.to_dict())
    with kept_files.writable_process_scope(False):
        assert store.was_sent(row.stable_id)
        assert store.terminal_receipt(row.stable_id) == {"disposition": "sent"}
        with pytest.raises(ProjectionReadUnavailableError) as status:
            store.pending()
        assert status.value.reason == "projection_incomplete"


def test_directory_to_key_cursor_keeps_published_counts_not_the_running_subtotal(tmp_path):
    published = {"as_of": 12, "by_reason": {"DELIVERY_RECIPIENT_REJECTED": 2}, "count_complete": True}
    old = {**published, "phase": "sent", "scan": {"directory_identity": [1, 2], "offset": 3},
           "observed": {"DELIVERY_RECIPIENT_REJECTED": 1}}
    result = settlement._advance_kept_page(None, tmp_path, None, old, 20, items=0, size=0, deadline=None)
    assert not result["complete"]
    assert result["cursor"] == {**published, "phase": "pending"}


def test_new_ordinary_pending_before_cursor_is_visited_in_same_round(tmp_path, monkeypatch):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    low, high = sorted((PendingGatewayReply(key, "feishu", "owner", key) for key in ("first", "second")),
                       key=lambda r: store._pending_path(r.stable_id).name)
    monkeypatch.setattr(settlement, "time", SimpleNamespace(monotonic=lambda: 1.0))
    with kept_files.writable_process_scope():
        store.put_if_absent(high)
        target = store._kept_target()

        def page(cursor):
            return settlement._advance_kept_page(_HostSettlementIO, store.root, target, cursor, 100,
                                                  items=1, size=4 * settlement._RECORD_BYTES, deadline=None)

        first = page({"phase": "pending"})
        assert first["cursor"]["scan"]["after_key"] == store._pending_path(high.stable_id).name
        store.put_if_absent(low)
        second = page(first["cursor"])
        assert second["cursor"]["phase"] == "pending"
        assert second["cursor"]["scan"]["after_key"] == store._pending_path(low.stable_id).name


def test_normal_census_checkpoint_requests_a_nonblocking_write(tmp_path, monkeypatch):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    with kept_files.writable_process_scope():
        store._kept_target()
        waits = []
        begin = kept_files._begin_write

        def observed(conn, path, wait_ms, **options):
            waits.append(wait_ms)
            return begin(conn, path, wait_ms, **options)

        monkeypatch.setattr(kept_files, "_begin_write", observed)
        saved = settlement._publish_kept_shared_cursor(tmp_path, "gateway", "", {"phase": "pending"},
                                                      settlement.time.monotonic() + 5)
        assert saved and waits == [0]


def test_saved_content_budget_reads_metadata_and_only_meters_materialized_bodies(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    path = store._sent_path("request")
    meter = [0]
    with kept_files.writable_process_scope():
        body = b"ordinary text receipt"
        put_kept(path, body)
        omitted, metadata = settlement._bounded_kept_record(path, len(body) - 1, meter)
        assert omitted is None and metadata.st_size == len(body) and meter == [0]
        exact, current = settlement._bounded_kept_record(path, len(body), meter)
        assert exact == body and current == metadata and meter == [len(body)]

def test_multipage_backfill_publishes_after_the_last_outbound_and_inbound_page(tmp_path, monkeypatch):
    root = tmp_path / "channel-delivery"
    outbound = GatewayReplyDeliveryStore(root)
    inbound = GatewayIngressStore(root)
    pages = {"records": [], "pending": []}
    listing = kept_files.listing_page

    def counted(directory, *, after, limit):
        result = listing(directory, after=after, limit=limit)
        if directory.name in pages:
            table, key = (("gw_ingress_meta", "indexed_changes_v2") if directory.name == "records"
                          else ("ch_delivery_meta", "indexed_pending_v2"))
            with kept_files.read_connection(tmp_path) as db:
                assert db.execute(f"SELECT value FROM {table} WHERE key=?", (key,)).fetchone() is None
            pages[directory.name].append(len(result[0]))
        return result

    with kept_files.writable_process_scope():
        for n in range(129):
            name = str(n)
            reply = PendingGatewayReply(name, "feishu", "owner", name)
            put_kept(outbound._pending_path(name), reply.to_dict())
            incoming = build_gateway_ingress_record(channel="feishu", user_id="owner", conversation_id="room",
                                                    provider_message_id=name, content="hello", metadata={"owner_id": "owner"},
                                                    timestamp=1, now=1)
            put_kept(inbound._record_path(incoming.ingress_id), incoming.to_dict())
        monkeypatch.setattr(kept_files, "listing_page", counted)
        first, after = outbound.pending_page(limit=128)
        last, _ = outbound.pending_page(limit=128, after=after)
        inbound.maintenance()
        assert pages == {"pending": [128, 1], "records": [128, 1]}
        assert len(first) == 128 and len(last) == 1
        with kept_files.read_connection(tmp_path) as db:
            assert db.execute("SELECT count(*) FROM gw_ingress_correlation").fetchone()[0] == 129


def test_adoption_preserves_the_previous_published_census(tmp_path):
    root = tmp_path / "channel-delivery"
    root.mkdir()
    old = root / "pending.sqlite3"
    cookie = json.dumps({"host_settle_v1": {"as_of": 10, "by_reason": {"DELIVERY_RECIPIENT_REJECTED": 2},
                                           "count_complete": True}})
    with closing(sqlite3.connect(old)) as db, db:
        db.execute("CREATE TABLE migration(legacy INTEGER,cookie TEXT)")
        db.execute("INSERT INTO migration VALUES (0,?)", (cookie,))
    with kept_files.writable_process_scope():
        store = GatewayReplyDeliveryStore(root)
        store._kept_target()
        with kept_files.read_connection(tmp_path) as db:
            assert db.execute("SELECT value FROM ch_delivery_meta WHERE key='host_settle_cursor'").fetchone()[0] == cookie
        assert not old.exists()


def test_existing_receipt_excludes_ordinary_duplicate_and_preserves_the_saved_pending(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    pending = PendingGatewayReply("request", "feishu", "owner", "message")
    with kept_files.writable_process_scope():
        put_kept(store._pending_path(pending.stable_id), pending.to_dict())
        put_kept(store._sent_path(pending.stable_id), {"request_id": "request", "disposition": "sent"})
        assert store.pending() == [] and store.was_sent("request")
        assert kept_json(store._pending_path("request")) == pending.to_dict()
        with kept_files.read_connection(tmp_path) as db:
            assert db.execute("SELECT count(*) FROM ch_delivery_meta WHERE value='receipt_key_present'").fetchone()[0] == 1

def test_census_waits_for_first_publication_without_building_the_ledger(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    row = PendingGatewayReply("request", "feishu", "owner", "message")
    with kept_files.writable_process_scope():
        put_kept(store._pending_path(row.stable_id), row.to_dict())
        state = {"phase": "pending"}
        result = settlement.advance_page(_HostSettlementIO, store.root, state, 100)
        assert result["cursor"] == state and not result["complete"]
        assert result["deferred_reason"] == "projection_incomplete"
        assert not kept_files.is_name_marked(tmp_path, "gateway_channel_delivery_pending_ledger", scope="gateway")


def _worker(tmp_path, facts=None, **steps):
    store = GatewayIngressStore(tmp_path / "channel-delivery")
    calls = {"prepare_payload": lambda record: {"goal": record.content},
             "submit_payload": lambda record: {"ok": True, "request_id": "request"},
             "advance_submission": lambda record: GatewayIngressAdvance(state="placeholder_ready", progress_handle="card"),
             "handoff_reply": lambda record: None, **steps}
    worker = GatewayAdapterDeliveryWorker(store, reply_worker=SimpleNamespace(), **calls)
    record = build_gateway_ingress_record(channel="feishu", user_id="owner", conversation_id="room", provider_message_id="message",
                                          content="hello", metadata={"owner_id": "owner", **(facts or {})}, timestamp=1, now=1)
    assert store.put_if_absent(record)[1]
    return worker, store, record


@contextmanager
def _written_states():
    """这段时间里，入站记录各写成了什么状态，一次写入一项。"""
    real, seen = GatewayIngressStore._write_kept_indexed_in_tx, []

    def note(conn, kidx, path, row):
        seen.append(row.state)
        real(conn, kidx, path, row)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(GatewayIngressStore, "_write_kept_indexed_in_tx", staticmethod(note))
        yield seen


def test_a_plain_message_is_written_three_times_after_it_was_accepted(tmp_path):
    held = []
    with kept_files.writable_process_scope():
        worker, store, record = _worker(tmp_path, handoff_reply=lambda row: held.append(row))
        with _written_states() as written:
            assert worker._process_record(record, 10.0) == 1
        assert written == ["payload_ready", "submitted", "completed"]  # 领取和备好正文一笔；交给回复和办完一笔
        done = store._read_record(store._record_path(record.ingress_id))
    assert (done.state, done.claim_owner, done.claim_expires_at, done.claim_epoch) == ("completed", "", 0.0, 1)
    assert (held[0].state, held[0].claim_owner, held[0].claim_epoch) == ("placeholder_ready", worker._claim_owner, 1)
    assert held[0].progress_handle == done.progress_handle == "card"


@pytest.mark.parametrize("facts", [{"media": [{"kind": "image"}]}, {"feishu_parent_id": "om_parent"}, {"feishu_chat_type": "group"}])
def test_a_message_that_needs_more_than_its_own_text_is_claimed_before_anything_is_fetched(tmp_path, facts):
    with kept_files.writable_process_scope():
        def prepare(row):
            stored = store._read_record(store._record_path(row.ingress_id))
            assert (stored.state, stored.claim_owner) == ("prepared", worker._claim_owner)
            return {"goal": row.content}

        worker, store, record = _worker(tmp_path, facts=facts, prepare_payload=prepare)
        with _written_states() as written:
            assert worker._process_record(record, 10.0) == 1
        assert written == ["prepared", "payload_ready", "submitted", "completed"]


def test_messages_that_arrive_together_are_all_submitted_before_anyone_waits_for_the_channel(tmp_path):
    with kept_files.writable_process_scope():
        worker, store, record = _worker(tmp_path, advance_submission=lambda record: pytest.fail("the channel comes later"))
        assert worker._process_record(record, 10.0, crowded=lambda: True) == 0
        left = store._read_record(store._record_path(record.ingress_id))
        assert (left.state, left.claim_owner) == ("submitted", "")
        worker._advance_submission = lambda record: GatewayIngressAdvance(state="placeholder_ready", progress_handle="card")
        assert worker._process_record(left, left.updated_at, crowded=lambda: True) == 1


def test_a_message_goes_on_to_the_channel_while_a_place_is_free(tmp_path):
    with kept_files.writable_process_scope():
        worker, store, record = _worker(tmp_path)
        assert worker._process_record(record, 10.0, crowded=lambda: False) == 1
        assert store._read_record(store._record_path(record.ingress_id)).claim_epoch == 1


@pytest.mark.parametrize("failing", ["handoff", "completion"])
def test_a_reply_that_could_not_be_registered_keeps_its_placeholder_for_the_next_try(tmp_path, monkeypatch, failing):
    registered = []

    def handoff(row):
        if failing == "handoff" and not registered:
            registered.append("refused")
            raise OSError("disk full")
        with kept_files.transaction(kept_files.resolve_kept_dir_ref(store.root / "pending").root) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS handed (handle TEXT)")
            conn.execute("INSERT INTO handed VALUES (?)", (row.progress_handle,))

    with kept_files.writable_process_scope():
        worker, store, record = _worker(tmp_path, handoff_reply=handoff,
                                        advance_submission=_only_once(GatewayIngressAdvance("placeholder_ready", progress_handle="card")))
        if failing == "completion":
            real = store.commit_claim

            def commit(expected, replacement, **options):
                if replacement.state == "completed" and not registered:
                    registered.append("refused")
                    raise OSError("disk full")
                return real(expected, replacement, **options)

            monkeypatch.setattr(store, "commit_claim", commit)
        assert worker._process_record(record, 10.0) == 1  # 原来的两步：先记住占位编号，再登记
        done = store._read_record(store._record_path(record.ingress_id))
        with kept_files.read_connection(kept_files.resolve_kept_dir_ref(store.root / "pending").root) as conn:
            handed = [row[0] for row in conn.execute("SELECT handle FROM handed")]
    assert registered == ["refused"] and handed == ["card"]
    assert (done.state, done.progress_handle) == ("completed", "card")


def _only_once(answer):
    given = []

    def step(_record):
        assert not given, "the placeholder is sent only once"
        given.append(answer)
        return answer
    return step


def test_a_stop_command_leaves_the_stop_lane_before_its_answer_is_sent(tmp_path):
    asked = []

    def advance(record):
        asked.append(record.state)
        return GatewayIngressAdvance(state=INGRESS_STOP_REPLY_PENDING if len(asked) == 1 else "completed")

    with kept_files.writable_process_scope():
        worker, store, record = _worker(tmp_path, advance_submission=advance)
        assert worker._process_record(record, 10.0, crowded=lambda: False) == 0
        left = store._read_record(store._record_path(record.ingress_id))
        assert (left.state, left.claim_owner, asked) == (INGRESS_STOP_REPLY_PENDING, "", ["submitted"])


def test_every_step_renews_the_claim_it_keeps(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter import ingress

    clock = [1000.0]
    monkeypatch.setattr(ingress.time, "time", lambda: clock[0])
    seen = []

    def slow(answer):
        def step(record):
            clock[0] += worker._claim_ttl - 1
            return answer
        return step

    def note(record):
        seen.append(record.claim_expires_at - clock[0])
        return {"ok": True, "request_id": "request"}

    with kept_files.writable_process_scope():
        def submit(row):
            answer = note(row)
            clock[0] += worker._claim_ttl - 1
            return answer

        def advance(row):
            seen.append(row.claim_expires_at - clock[0])
            return GatewayIngressAdvance(state="placeholder_ready")

        worker, store, record = _worker(tmp_path, facts={"media": [{"kind": "image"}]}, prepare_payload=slow({"goal": "hello"}),
                                        submit_payload=submit, advance_submission=advance)
        assert worker._process_record(record, clock[0]) == 1
    assert seen == [worker._claim_ttl, worker._claim_ttl]


def test_a_claim_that_still_has_time_is_not_written_again_only_to_move_its_end(tmp_path):
    ends = []

    def submit(row):
        ends.append(row.claim_expires_at)
        return {"ok": True, "request_id": "request"}

    def advance(row):
        ends.append(row.claim_expires_at)
        return GatewayIngressAdvance(state="placeholder_ready")

    with kept_files.writable_process_scope():
        worker, _store, record = _worker(tmp_path, submit_payload=submit, advance_submission=advance)
        assert worker._process_record(record, 10.0) == 1
    assert len(ends) == 2 and ends[0] == ends[1]


def test_a_stop_between_two_steps_gives_the_message_back_at_once(tmp_path):
    def prepare(record):
        worker._stop.set()
        return {"goal": "hello"}

    with kept_files.writable_process_scope():
        worker, store, record = _worker(tmp_path, facts={"media": [{"kind": "image"}]}, prepare_payload=prepare)
        assert worker._process_record(record, 10.0) == 0
        left = store._read_record(store._record_path(record.ingress_id))
        assert (left.state, left.claim_owner) == ("payload_ready", "")
        assert [row.ingress_id for row in store.due_lane_heads(left.updated_at, urgent=False, limit=4)] == [record.ingress_id]


def test_a_step_that_fails_keeps_the_finished_ones_and_waits_its_turn(tmp_path):
    def broken(record):
        raise OSError("network")

    with kept_files.writable_process_scope():
        worker, store, record = _worker(tmp_path, advance_submission=broken)
        assert worker._process_record(record, 10.0) == 0
        left = store._read_record(store._record_path(record.ingress_id))
        assert (left.state, left.claim_owner, left.processing_attempts) == ("submitted", "", 1)
        assert left.next_attempt_at > left.updated_at


def test_a_message_taken_over_meanwhile_is_left_to_its_new_owner(tmp_path):
    def submit(record):
        later = store.claim(store._read_record(store._record_path(record.ingress_id)), owner="other",
                            now=record.claim_expires_at + 1, ttl=60)
        assert later.claim_epoch == record.claim_epoch + 1
        return {"ok": True, "request_id": "request"}

    with kept_files.writable_process_scope():
        worker, store, record = _worker(tmp_path, submit_payload=submit)
        assert worker._process_record(record, 10.0) == 0
        left = store._read_record(store._record_path(record.ingress_id))
        assert (left.state, left.claim_owner) == ("payload_ready", "other")


def test_nobody_waiting_for_a_sign_in_takes_no_write_lock(tmp_path, monkeypatch):
    with kept_files.writable_process_scope():
        _, store, _ = _worker(tmp_path)
        assert store.pending_auth_users("feishu", limit=1) == []

        def refuse(*args, **options):
            raise AssertionError("nobody waits, nothing to write")

        monkeypatch.setattr(kept_files, "_begin_write", refuse)
        assert store.pending_auth_users("feishu", limit=1) == []
