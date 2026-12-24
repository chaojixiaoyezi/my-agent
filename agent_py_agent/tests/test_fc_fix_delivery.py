"""单一虚构用户的本地收发账；不用飞书服务。"""
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply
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
