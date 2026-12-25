"""回复和进度的外发意图都要在调用渠道前落盘。"""

import time

import pytest

from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    PendingGatewayReply,
)
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("progress", [False, True])
def test_dispatch_starts_with_one_durable_intent(tmp_path, progress):
    root = tmp_path / "gateway"
    root.mkdir()
    trace, before_send = [], []

    def send(row, text):
        assert row.dispatch["state"] == "dispatch-started"
        before_send.append([s for s in trace if s.startswith("PRAGMA synchronous=")])
        return True

    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(root)
        try:
            worker = GatewayReplyDeliveryWorker(
                GatewayReplyDeliveryStore(root / "channel-delivery"),
                poll_response=lambda row: None if progress else "完成",
                poll_progress=lambda row: (["第一步"], 1) if progress else None,
                deliver_response=send, deliver_progress=send)
            worker.enqueue(PendingGatewayReply(
                request_id="r", channel="feishu", user_id="owner", message_id="msg",
                conversation_id="room", created_at=time.time()))
            with kept_files.read_connection(root) as conn:
                conn.set_trace_callback(trace.append)
            worker.run_once()
            assert len(before_send) == 1
            assert before_send[0][-1] == "PRAGMA synchronous=FULL"
            assert len(before_send[0]) == (2 if progress else 1)
        finally:
            kept_files.close_connections(root, scope="gateway")
