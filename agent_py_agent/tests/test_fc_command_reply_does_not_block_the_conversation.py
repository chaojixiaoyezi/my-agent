"""命令的回话送不出去（比如原消息已经撤回）时，同一会话后面的消息照常往下办，回话自己重试，试够了就放下。"""
from __future__ import annotations

import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.adapter.ingress_index import INGRESS_STOP_REPLY_PENDING, ingress_lane
from agent_py_agent.agent.adapter.manager import (
    _COMMAND_REPLY_MAX_ATTEMPT_COUNT,
    ChannelManager,
    GatewayAskSubmission,
)
from agent_py_agent.agent.adapter.protocol import IncomingMessage
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_adapter_manager import DummyAdapter

pytestmark = pytest.mark.usefixtures("gateway_client_credential")

ANSWERS = {
    "/status": GatewayAskSubmission("", status="control", kind="status", message="空闲。"),
    "/stop": GatewayAskSubmission("", status="control", kind="stop", message="已停止。", control_state="completed"),
    "坏附件": {"ok": False, "kind": "input_error", "error_code": "INBOUND_MEDIA_INVALID", "message": "附件打不开。"},
}


class _Feishu(DummyAdapter):
    """refused 里的消息已被撤回，回复它们时平台每次都拒绝。"""

    def __init__(self):
        super().__init__()
        self.adapter_name = "feishu"
        self.refused, self.tried, self.sent = set(), [], []

    def finalize_response(self, user_id, handle, message):
        original = message.metadata["reply_to"]
        self.tried.append(original)
        if original in self.refused:
            return False
        self.sent.append((original, message.content))
        return True


class _Chat:
    """一个会话、真的收件循环；网关的回答由 ANSWERS 给出，其余消息都当普通问题收下。"""

    def __init__(self, state_dir, monkeypatch, *refused):
        self.manager, self.adapter, self.handed_over = ChannelManager(delivery_state_dir=state_dir), _Feishu(), []
        self.adapter.refused.update(refused)
        self.manager.register_adapter(self.adapter)
        self.worker, self.submitted = self.manager._delivery_worker, []
        self.worker._poll_interval = 0.02
        monkeypatch.setattr(self.manager, "_submit_gateway_payload", self._submit)
        monkeypatch.setattr(self.worker, "_handoff_reply", lambda row: self.handed_over.append(row.provider_message_id))

    def _submit(self, _payload, message):
        self.submitted.append(message.message_id)
        return ANSWERS.get(message.content) or GatewayAskSubmission(f"req-{message.message_id}")

    def say(self, number, content):
        assert self.manager.route_message(IncomingMessage(
            channel="feishu", user_id="ou_one", conversation_id="oc_one", content=content, message_id=f"om_{number}",
            timestamp=float(number)))

    def run_until(self, happened):
        self.worker.start()
        try:
            give_up = time.monotonic() + 8
            while not happened() and time.monotonic() < give_up:
                time.sleep(0.01)
        finally:
            self.worker.stop()
        assert happened(), (self.submitted, self.handed_over, self.adapter.tried, self.open())

    def open(self):
        return [(row.provider_message_id, row.state) for row in self.worker.store.pending()]


@pytest.fixture(params=["database", "files"])
def state_dir(request, tmp_path):
    with kept_files.writable_process_scope(request.param == "database"):
        yield tmp_path / "gateway" / "channel_deliveries"


@pytest.mark.parametrize("command", ["/status", "/stop"])
def test_later_messages_go_on_while_the_reply_is_refused(state_dir, monkeypatch, command):
    chat = _Chat(state_dir, monkeypatch, "om_1")
    chat.say(1, command)
    chat.say(2, "后面的问题")
    chat.say(3, "再后面的问题")
    chat.run_until(lambda: chat.handed_over == ["om_2", "om_3"])
    assert chat.submitted == ["om_1", "om_2", "om_3"]
    assert chat.open() == [("om_1", INGRESS_STOP_REPLY_PENDING)]
    assert set(chat.adapter.tried) == {"om_1"} and chat.adapter.sent == []


def test_the_reply_still_arrives_once_after_a_restart(state_dir, monkeypatch):
    first = _Chat(state_dir, monkeypatch, "om_1")
    first.say(1, "/status")
    first.run_until(lambda: first.open() == [("om_1", INGRESS_STOP_REPLY_PENDING)] and len(first.adapter.tried) >= 2)
    row, = first.worker.store.pending()
    assert first.worker.store.compare_and_swap(row, replace(row, next_attempt_at=0.0))
    second = _Chat(state_dir, monkeypatch)
    second.say(2, "/status")
    second.run_until(lambda: not second.open())
    assert sorted(second.adapter.sent) == [("om_1", "空闲。"), ("om_2", "空闲。")]
    assert second.submitted == ["om_2"]


@pytest.mark.parametrize(("attempts", "left"), [(_COMMAND_REPLY_MAX_ATTEMPT_COUNT - 1, 1), (_COMMAND_REPLY_MAX_ATTEMPT_COUNT, 0)])
def test_a_reply_nobody_accepts_is_put_down_in_the_end(state_dir, monkeypatch, caplog, attempts, left):
    chat = _Chat(state_dir, monkeypatch, "om_1")
    chat.say(1, "/status")
    chat.run_until(lambda: len(chat.adapter.tried) >= 2)
    row, = chat.worker.store.pending()
    assert chat.worker.store.compare_and_swap(row, replace(row, processing_attempts=attempts, next_attempt_at=0.0))
    tried = len(chat.adapter.tried)
    chat.run_until(lambda: len(chat.adapter.tried) > tried and len(chat.open()) == left)
    assert ("COMMAND_REPLY_GIVEN_UP" in caplog.text) is not bool(left)
    assert chat.submitted == ["om_1"]


def test_a_refused_message_that_cannot_be_answered_does_not_block_either(state_dir, monkeypatch):
    chat = _Chat(state_dir, monkeypatch, "om_1")
    monkeypatch.setattr(chat.manager, "_submit_gateway_payload", chat._submit)
    monkeypatch.setattr(chat.worker, "_submit_payload", lambda row: (
        ANSWERS["坏附件"] if row.content == "坏附件" else {"request_id": f"req-{row.provider_message_id}", "status": "queued"}))
    chat.say(1, "坏附件")
    chat.say(2, "后面的问题")
    chat.run_until(lambda: chat.handed_over == ["om_2"])
    assert chat.open() == [("om_1", INGRESS_STOP_REPLY_PENDING)]


def test_only_a_reply_that_failed_leaves_the_queue_of_its_conversation(state_dir, monkeypatch):
    chat = _Chat(state_dir, monkeypatch)
    chat.say(1, "/status")
    chat.say(2, "后面的问题")
    first, second = chat.worker.store.pending()
    assert ingress_lane(first) == ingress_lane(second)
    moved = ingress_lane(replace(first, state=INGRESS_STOP_REPLY_PENDING))
    assert moved != ingress_lane(first) and moved[1] is False
    chat.run_until(lambda: chat.handed_over == ["om_2"] and not chat.open())
    assert chat.adapter.sent == [("om_1", "空闲。")] and chat.adapter.tried == ["om_1"]
