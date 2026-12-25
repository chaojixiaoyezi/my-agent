"""网关在收下一条飞书消息之前就没了：这条消息要按同一编号再交一次，不能记成“结果未知”就不管了。"""
from __future__ import annotations

import io
import json
from http.client import RemoteDisconnected
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from agent_py_agent.agent.adapter import manager as im
from agent_py_agent.agent.adapter.protocol import IncomingMessage
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.tests.test_adapter_ingress import _register_dummy, _reset_ingress_backoff

ACCEPTED = {"status": "queued", "disposition": "queued", "input_state": "queued", "delivery_status": "accepted"}


def _answer(**body):
    stream = io.BytesIO(json.dumps(body).encode())
    stream.status = 200
    return stream


class _Gateway:
    """第一次交消息时连接断掉；after_death 是这时去问编号得到的回答，之后网关恢复正常。"""

    def __init__(self, request_id, after_death):
        self.request_id, self.after_death, self.posts, self.asked = request_id, after_death, [], []

    def __call__(self, request, **_):
        if request.selector == "/ask":
            self.posts.append(json.loads(request.data))
            if len(self.posts) == 1:
                raise RemoteDisconnected("gateway died")
            return _answer(request_id=self.request_id, **ACCEPTED)
        self.asked.append(request.selector)
        if self.after_death == "gone":
            raise URLError(ConnectionRefusedError())
        if self.after_death == "no_record":
            raise HTTPError(request.full_url, 404, "", {}, io.BytesIO(b"{}"))
        return _answer(request_id=self.request_id, target_turn_id="", **ACCEPTED)


def _hand_over_once(monkeypatch, tmp_path, after_death):
    manager = im.ChannelManager(gateway_port=18421, delivery_state_dir=tmp_path / "delivery")
    manager._reply_poll_client.credentials = SimpleNamespace(headers=lambda: {})
    adapter = _register_dummy(manager)
    message = IncomingMessage(channel="feishu", user_id="ou_example", content="第二句", message_id="om_example",
                              conversation_id="oc_example")
    request_id, _ = http_input_identity(user_id=message.user_id, channel="feishu", conversation_id="oc_example",
                                        message_id=message.message_id)
    gateway = _Gateway(request_id, after_death)
    monkeypatch.setattr(im, "open_authenticated_request", gateway)
    monkeypatch.setattr(manager._reply_delivery, "_poll_response", lambda _: None)
    monkeypatch.setattr(manager._reply_delivery, "_poll_progress", None)
    assert manager.route_message(message)
    manager._delivery_worker.run_once()
    assert set(gateway.asked) == {f"/input-status/{request_id}"}
    return manager, gateway, adapter


# 函数用途: 网关没有记录或人已经不在：消息留在待交状态，重启后原样再交一次，之后等的是它自己的结果。
@pytest.mark.parametrize("after_death", ["gone", "no_record"])
def test_a_message_the_gateway_never_recorded_is_handed_over_again(monkeypatch, tmp_path, after_death):
    manager, gateway, adapter = _hand_over_once(monkeypatch, tmp_path, after_death)
    waiting, = manager._delivery_worker.store.pending()
    assert waiting.state == "payload_ready" and waiting.processing_attempts == 1
    assert manager._reply_delivery.store.pending() == []
    _reset_ingress_backoff(manager)
    manager._delivery_worker.run_once()
    assert len(gateway.posts) == 2 and gateway.posts[0] == gateway.posts[1]
    assert manager._delivery_worker.store.pending() == []
    reply, = manager._reply_delivery.store.pending()
    assert (reply.request_id, reply.watch_kind) == (gateway.request_id, "request_result")
    assert adapter._send_calls == []


# 函数用途: 网关其实已经收下，只是回包断了：接着等原请求，不交第二次。
def test_a_message_the_gateway_holds_is_not_handed_over_twice(monkeypatch, tmp_path):
    manager, gateway, _ = _hand_over_once(monkeypatch, tmp_path, "holds")
    assert len(gateway.posts) == 1 and manager._delivery_worker.store.pending() == []
    assert [reply.request_id for reply in manager._reply_delivery.store.pending()] == [gateway.request_id]
