"""单一虚构用户的本地收发账；不用飞书服务。"""
import pytest

from agent_py_agent.agent.adapter import host_delivery_settlement as settlement
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply, _HostSettlementIO
from agent_py_agent.agent.adapter.ingress import GatewayIngressStore, build_gateway_ingress_record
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
                                     provider_message_id=key, content="hello", metadata={}, timestamp=1, now=1)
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
    monkeypatch.setattr(settlement.time, "monotonic", lambda: 1.0)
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
        def observed(conn, path, wait_ms):
            waits.append(wait_ms)
            return begin(conn, path, wait_ms)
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
