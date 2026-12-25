"""收消息的循环：读自己那个库出一次错，这一趟作罢，下一趟照常；不能停到有人再发一条消息才接着走。"""
from __future__ import annotations

import sqlite3
import time

import pytest

from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
)
from agent_py_agent.agent.adapter.ingress import (
    GatewayAdapterDeliveryWorker,
    GatewayIngressAdvance,
    GatewayIngressStore,
    build_gateway_ingress_record,
)
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("failing", ["due_lane_heads", "maintenance", "prune_terminal_records"])
@pytest.mark.parametrize("error", [sqlite3.OperationalError("database is locked"),
                                   sqlite3.OperationalError("unable to open database file"),
                                   sqlite3.DatabaseError("disk I/O error"), OSError(24, "Too many open files")],
                         ids=["locked", "descriptors", "disk", "file"])
def test_messages_already_received_go_on_after_a_database_error(tmp_path, monkeypatch, failing, error):
    spool, done, failures = tmp_path / "gateway" / "channel_deliveries", [], []
    with kept_files.writable_process_scope(True):
        store = GatewayIngressStore(spool)
        store.put_if_absent(build_gateway_ingress_record(
            channel="feishu", user_id="ou-alice", conversation_id="oc-room", provider_message_id="om-1",
            content="你好", metadata={"owner_id": "local/main"}, timestamp=1.0, now=1.0))
        real = getattr(store, failing)

        def once_broken(*args, **kwargs):
            if len(failures) < 2:
                failures.append(failing)
                raise error
            return real(*args, **kwargs)

        monkeypatch.setattr(store, failing, once_broken)
        worker = GatewayAdapterDeliveryWorker(
            store,
            reply_worker=GatewayReplyDeliveryWorker(GatewayReplyDeliveryStore(spool), poll_response=lambda _r: None,
                                                    deliver_response=lambda _r, _t: True),
            prepare_payload=lambda _r: {"kind": "ask", "prompt": "x", "metadata": {}},
            submit_payload=lambda r: {"request_id": f"req-{r.provider_message_id}", "status": "queued"},
            advance_submission=lambda _r: GatewayIngressAdvance("placeholder_ready", ""),
            handoff_reply=lambda r: done.append(r.provider_message_id), poll_interval=0.02)
        worker.start()
        try:
            give_up = time.monotonic() + 8
            while not done and time.monotonic() < give_up:
                time.sleep(0.01)
        finally:
            worker.stop()
    assert failures == [failing] * 2
    assert done == ["om-1"]
