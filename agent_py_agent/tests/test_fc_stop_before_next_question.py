"""先发 /stop 再发新问题：停止还没交给网关时，新问题要等它，不能抢先进去再被它一起停掉。"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace

import pytest

from agent_py_agent.agent.adapter.ingress import GatewayIngressStore, build_gateway_ingress_record
from agent_py_agent.agent.adapter.ingress_index import INGRESS_STOP_REPLY_PENDING
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(params=["database", "files", "memory"])
def store(request, tmp_path):
    kept = request.param == "database"
    root = tmp_path / "gateway" / "channel_deliveries"
    with kept_files.writable_process_scope(kept) if request.param != "memory" else nullcontext():
        opened = GatewayIngressStore(None if request.param == "memory" else root)
        yield opened
        opened.close()


def _message(store, number, content, at, *, chat="oc_one", **changes):
    row = replace(build_gateway_ingress_record(
        channel="feishu", user_id="ou_one", conversation_id=chat, provider_message_id=f"om_{number}", content=content,
        metadata={"owner_id": "local/main"}, timestamp=at, now=at), **changes)
    assert store.put_if_absent(row)[1]
    return row


def _due(store, *, urgent=False, now=100.0):
    return [row.content for row in store.due_lane_heads(now, urgent=urgent, limit=8)]


def test_a_question_waits_for_an_earlier_stop(store):
    stop = _message(store, 1, "/stop", 10.0, state="payload_ready", next_attempt_at=130.0)
    _message(store, 2, "新问题", 11.0)
    _message(store, 3, "别的会话", 12.0, chat="oc_two")
    assert _due(store) == ["别的会话"] and _due(store, urgent=True) == []
    assert _due(store, urgent=True, now=131.0) == ["/stop"] and _due(store, now=131.0) == ["别的会话"]
    # 停止已经被受理，只剩它自己的回话没送出去：回话走自己的车道，不再挡后面的问题。
    assert store.compare_and_swap(stop, replace(stop, state=INGRESS_STOP_REPLY_PENDING, next_attempt_at=0.0))
    assert _due(store) == ["/stop", "新问题", "别的会话"] and _due(store, urgent=True) == []
    accepted = next(row for row in store.pending() if row.content == "/stop")
    assert store.compare_and_swap(accepted, replace(accepted, state="completed"))
    assert _due(store) == ["新问题", "别的会话"]


def test_a_stop_never_holds_what_was_sent_before_it(store):
    _message(store, 1, "先发的问题", 9.0)
    _message(store, 2, "/stop", 10.0, state="payload_ready", next_attempt_at=130.0)
    assert _due(store) == ["先发的问题"]
