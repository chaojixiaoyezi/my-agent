"""LLM: 测试通道管理器 — 注册、路由、启停。

给人看的解释：
测试 ChannelManager 的各项能力：适配器注册/查询/列表、启停管理。
gateway HTTP 调用使用 mock，不实际发起网络请求。
"""

from __future__ import annotations

import logging
import tempfile
import threading
import time
import urllib.error
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.usefixtures("gateway_client_credential")

from agent_py_agent.agent.adapter.base import BaseChannelAdapter
from agent_py_agent.agent.adapter.delivery import (
    GatewayControlReceiptResult,
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    GatewayReplyQuarantineError,
    GatewayReplyReceiptCallbacks,
    PendingGatewayReply,
)
from agent_py_agent.agent.adapter.manager import (
    ChannelManager,
    GatewayAskSubmission,
    _gateway_ask_payload,
    _gateway_submission_watch_kind,
)
from agent_py_agent.agent.adapter.protocol import IncomingMessage, OutgoingMessage
from agent_py_agent.agent.conversation.channels import HOST_PATH_REDACTION_NOTE
from agent_py_agent.agent.delivery.registry import ChannelStopResult


class DummyAdapter(BaseChannelAdapter):
    """测试用伪适配器。"""

    adapter_name = "dummy"

    def __init__(self) -> None:
        super().__init__({})
        self._start_called = False
        self._stop_called = False
        self._send_calls: list[tuple[str, OutgoingMessage]] = []
        self._session_lock_enabled = False

    def start(self) -> None:
        self._running = True
        self._start_called = True

    def stop(self) -> ChannelStopResult:
        self._running = False
        self._stop_called = True
        return ChannelStopResult("exited", str(getattr(self, "_generation_ref", "") or ""))

    def send_message(self, user_id: str, message: OutgoingMessage) -> bool:
        self._send_calls.append((user_id, message))
        return True


class ProviderIdempotentDummyAdapter(DummyAdapter):
    provider_idempotent_delivery = True

    def __init__(
        self,
        provider_messages: dict[str, tuple[str, str]],
        attempts: list[str],
    ) -> None:
        super().__init__()
        self.provider_messages = provider_messages
        self.attempts = attempts

    def finalize_response(
        self,
        user_id: str,
        handle: str,
        message: OutgoingMessage,
    ) -> bool:
        del handle
        key = str(message.metadata.get("delivery_idempotency_key") or "")
        self.attempts.append(key)
        self.provider_messages.setdefault(key, (user_id, message.content))
        return True


def test_gateway_payload_preserves_structured_group_identity() -> None:
    message = IncomingMessage(
        channel="feishu",
        user_id="ou_sender",
        content="开始工作",
        message_id="om_1",
        conversation_id="oc_group:thread-1",
        metadata={"feishu_chat_type": "group", "feishu_chat_id": "oc_group"},
    )

    payload = _gateway_ask_payload(message)

    assert payload["metadata"]["channel_chat_type"] == "group"
    assert payload["metadata"]["channel_chat_id"] == "oc_group"


class TestChannelManagerRegistration:
    """测试通道管理器的适配器注册接口。"""

    def test_register_and_get(self) -> None:
        manager = ChannelManager()
        dummy = DummyAdapter()
        manager.register_adapter(dummy)
        assert manager.get_adapter("dummy") is dummy

    def test_list_adapters(self) -> None:
        manager = ChannelManager()
        a1 = DummyAdapter()
        a1.adapter_name = "one"
        a2 = DummyAdapter()
        a2.adapter_name = "two"
        manager.register_adapter(a1)
        manager.register_adapter(a2)
        assert sorted(manager.list_adapters()) == ["one", "two"]

    def test_get_nonexistent_returns_none(self) -> None:
        manager = ChannelManager()
        assert manager.get_adapter("notexist") is None

    def test_replace_existing_adapter(self) -> None:
        manager = ChannelManager()
        a1 = DummyAdapter()
        a1.adapter_name = "dup"
        a2 = DummyAdapter()
        a2.adapter_name = "dup"
        manager.register_adapter(a1)
        manager.register_adapter(a2)
        assert manager.get_adapter("dup") is a2


class TestChannelManagerLifecycle:
    """测试通道管理器启停。"""

    def test_start_all(self) -> None:
        manager = ChannelManager()
        a = DummyAdapter()
        manager.register_adapter(a)
        manager.start_all()
        assert a._start_called is True
        assert a.running is True
        status = manager.runtime_channel_statuses()[0]
        assert status["health"]["state"] == "healthy"
        a.stop()

    def test_start_all_sets_lifecycle_flag_only_after_adapter_start(self) -> None:
        manager = ChannelManager()
        adapter = DummyAdapter()
        observed_flags: list[bool] = []
        original_start = adapter.start

        def start() -> None:
            observed_flags.append(manager._lifecycle_started)
            original_start()

        adapter.start = start
        manager.register_adapter(adapter)

        manager.start_all()

        assert observed_flags == [False]
        assert manager._lifecycle_started is True
        manager.stop_all()

    def test_stop_all(self) -> None:
        manager = ChannelManager()
        a = DummyAdapter()
        manager.register_adapter(a)
        a.start()
        manager.stop_all()
        assert a._stop_called is True
        assert a.running is False
        status = manager.runtime_channel_statuses()[0]
        assert status["health"]["state"] == "stopped"

    def test_start_all_then_stop_all(self) -> None:
        manager = ChannelManager()
        for name in ("x", "y"):
            a = DummyAdapter()
            a.adapter_name = name
            manager.register_adapter(a)
        manager.start_all()
        manager.stop_all()
        for name in manager.list_adapters():
            adapter = manager.get_adapter(name)
            assert adapter is not None
            assert adapter.running is False


class TestChannelManagerActiveChannel:
    """测试活跃通道查询。"""

    def test_no_session_file_returns_none(self) -> None:
        manager = ChannelManager()
        manager.session_channel_file = Path("/nonexistent/file.json")
        assert manager.get_active_channel("user_1") is None

    def test_update_and_query_active_channel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            manager = ChannelManager()
            session_file = Path(td) / "sessions.json"
            manager.session_channel_file = session_file

            manager.update_active_channel("user_1", "feishu")
            assert manager.get_active_channel("user_1") == "feishu"

            manager.update_active_channel("user_1", "web")
            assert manager.get_active_channel("user_1") == "web"


class TestChannelManagerRouteMessage:
    """测试消息路由到 gateway。"""

    def test_route_calls_gateway_ask(self) -> None:
        manager = ChannelManager(gateway_port=8420)

        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)

        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="hello",
            message_id="m1",
            conversation_id="oc_chat1",
        )

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request") as mock_urlopen:
            # Mock gateway /ask 响应
            mock_resp = MagicMock()
            mock_resp.__enter__ = MagicMock(
                return_value=MagicMock(
                    read=MagicMock(return_value=b'{"request_id": "req_1"}')
                )
            )
            mock_resp.__exit__ = MagicMock(return_value=False)
            mock_urlopen.return_value = mock_resp

            assert manager.route_message(msg) is True
            # 回调线程只落 durable ingress，不在这里做媒体/Gateway/通道 IO。
            mock_urlopen.assert_not_called()
            assert manager._delivery_worker.run_once() == 1
            submitted = mock_urlopen.call_args_list[0].args[0]
            body = __import__("json").loads(submitted.data.decode("utf-8"))
            assert body["conversation_id"] == "oc_chat1"
            assert body["metadata"]["message_id"] == "m1"
            pending = manager._reply_delivery.store.pending()
            assert [item.request_id for item in pending] == ["req_1"]

    def test_gateway_ingress_returns_control_without_reply_queue(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="/btw 先确认事实",
            message_id="m-control",
            conversation_id="oc_chat1",
        )

        with patch.object(
            manager,
            "_submit_gateway_payload",
            return_value=GatewayAskSubmission(
                "req-live",
                "control",
                kind="steer",
                ok=True,
                message="已补充到当前任务。",
            ),
        ) as submit_ask, patch.object(
            manager, "_send_gateway_reply", return_value=True
        ) as send_reply:
            assert manager.route_message(msg) is True
            assert manager._delivery_worker.run_once() == 1

        submit_ask.assert_called_once()
        assert submit_ask.call_args.args[1].content == msg.content
        # 非管理员私聊：控制回执冻结的路径展示事实为空（只显示文件名），回复出口沿用该路由元数据（S12）。
        send_reply.assert_called_once_with(
            replace(msg, metadata={"host_path_display": ""}), "req-live", "已补充到当前任务。"
        )
        assert manager._reply_delivery.store.pending() == []

    def test_active_turn_ordinary_input_uses_durable_input_receipt_watcher(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="顺便回答一句，原任务继续",
            message_id="m-steer",
            conversation_id="oc_chat1",
        )

        with patch.object(
            manager,
            "_submit_gateway_payload",
            return_value=GatewayAskSubmission(
                "stable-input-1",
                "delivery_unknown",
                disposition="active_turn_input",
                delivery_status="unknown",
                input_state="active_pending",
                target_turn_id="req-live",
            ),
        ), patch.object(
            dummy,
            "send_progress_placeholder",
            return_value="typing-steer",
        ) as placeholder, patch.object(
            manager._reply_delivery,
            "_poll_input_receipt",
            return_value="active_pending",
        ) as poll_input, patch(
            "agent_py_agent.agent.adapter.manager.open_authenticated_request",
            side_effect=AssertionError("输入回执路由单测不得访问真实 Gateway"),
        ) as transport:
            # 同轮 run_once 会推进新建 watcher；显式冻结回执事实，不受本机已运行的 Gateway 影响。
            assert manager.route_message(msg) is True
            assert manager._delivery_worker.run_once() == 1

        placeholder.assert_called_once_with("ou_123", "m-steer")
        poll_input.assert_called_once()
        transport.assert_not_called()
        pending = manager._reply_delivery.store.pending()
        assert len(pending) == 1
        assert pending[0].request_id == "stable-input-1"
        assert pending[0].watch_kind == "input_receipt"

    def test_stop_discards_old_pending_reply_and_progress_placeholder(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        manager._reply_delivery.enqueue(
            PendingGatewayReply(
                "req-live",
                "feishu",
                "ou_123",
                "m-original",
                conversation_id="oc_chat1",
                progress_handle="typing-handle",
            )
        )
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="/stop",
            message_id="m-stop",
            conversation_id="oc_chat1",
        )

        with patch.object(
            manager,
            "_submit_gateway_payload",
            return_value=GatewayAskSubmission(
                "req-live",
                "control",
                kind="stop",
                ok=True,
                message="已收到停止请求。",
            ),
        ), patch.object(dummy, "clear_progress_placeholder") as clear, patch.object(
            manager, "_send_gateway_reply", return_value=True
        ) as send_reply:
            assert manager.route_message(msg) is True
            assert manager._delivery_worker.run_once() == 1

        assert manager._reply_delivery.store.pending() == []
        assert manager._reply_delivery.store.was_sent("req-live") is True
        clear.assert_called_once_with("ou_123", "typing-handle")
        send_reply.assert_not_called()

    def test_stop_without_live_turn_returns_structured_rejection(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="/stop",
            message_id="m-stop-idle",
            conversation_id="oc_chat1",
        )

        with patch.object(
            manager,
            "_submit_gateway_payload",
            return_value=GatewayAskSubmission(
                "",
                "control",
                kind="stop",
                ok=False,
                message="当前没有运行中的内容，无需停止。",
            ),
        ), patch.object(manager, "_send_gateway_reply", return_value=True) as send_reply:
            assert manager.route_message(msg) is True
            assert manager._delivery_worker.run_once() == 1

        send_reply.assert_called_once_with(
            replace(msg, metadata={"host_path_display": ""}),
            "control-m-stop-idle",
            "当前没有运行中的内容，无需停止。",
        )

    def test_stop_durable_while_unrelated_poll_and_cleanup_are_blocked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        manager = ChannelManager(gateway_port=8420, delivery_state_dir=tmp_path, delivery_poll_interval=0.02)
        adapter = DummyAdapter()
        adapter.adapter_name = "feishu"
        manager.register_adapter(adapter)
        reply = manager._reply_delivery
        worker = manager._delivery_worker
        reply._event_hub = None
        polling = threading.Event()
        release_poll = threading.Event()
        cleaning = threading.Event()
        release_cleanup = threading.Event()
        second_stop = threading.Event()
        monkeypatch.setattr(reply, "_poll_progress", None)

        def poll(record):
            if record.request_id == "busy-poll":
                polling.set()
                assert release_poll.wait(10)
            return None

        def clear(_user_id, handle):
            assert handle == "original-message:typing"
            receipt = reply.store.terminal_receipt("first-target")
            assert receipt["disposition"] == "discarded"
            cleaning.set()
            assert release_cleanup.wait(10)
            return True

        def submit(_payload, msg):
            if msg.message_id == "stop-two":
                second_stop.set()
                return GatewayAskSubmission("second-target", "control", kind="stop")
            return GatewayAskSubmission("first-target", "control", kind="stop")

        monkeypatch.setattr(reply, "_poll_response", poll)
        monkeypatch.setattr(adapter, "clear_progress_placeholder", clear)
        monkeypatch.setattr(manager, "_submit_gateway_payload", submit)
        reply.enqueue(PendingGatewayReply("busy-poll", "feishu", "ou_poll", "busy", conversation_id="oc_poll"))
        reply.enqueue(PendingGatewayReply(
            "first-target", "feishu", "ou_actor", "original-message", conversation_id="oc_first",
            progress_handle="original-message:typing", created_at=1.0,
        ))
        worker.start()
        try:
            assert polling.wait(5)
            assert manager.route_message(IncomingMessage(
                "feishu", "ou_actor", "/stop", "stop-one", conversation_id="oc_first",
            ))
            assert cleaning.wait(5)
            assert manager.route_message(IncomingMessage(
                "feishu", "ou_actor", "/stop", "stop-two", conversation_id="oc_second",
            ))
            assert second_stop.wait(5)
            assert not release_poll.is_set() and not release_cleanup.is_set()
        finally:
            release_poll.set()
            release_cleanup.set()
            worker.stop()

    def test_stop_placeholder_handoff_does_not_keep_same_room_urgent_head(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        manager = ChannelManager(gateway_port=8420, delivery_state_dir=tmp_path, delivery_poll_interval=0.02)
        adapter = DummyAdapter()
        adapter.adapter_name = "feishu"
        manager.register_adapter(adapter)
        reply = manager._reply_delivery
        reply._event_hub = None
        placeholder_started = threading.Event()
        release_placeholder = threading.Event()
        second_stop = threading.Event()
        monkeypatch.setattr(reply, "_poll_control_receipt", lambda _record: None)

        def submit(_payload, msg):
            if msg.message_id == "stop-followup":
                second_stop.set()
                return GatewayAskSubmission("next-target", "control", kind="stop")
            return GatewayAskSubmission(
                "first-target", "control", kind="stop", delivery_status="accepted",
                control_state="stop_convergence_pending", operation_id="first-stop-operation", receipt_id="first-stop-operation",
            )

        def placeholder(_user, message_id):
            assert message_id == "stop-initial"
            placeholder_started.set()
            assert release_placeholder.wait(10)
            return ""

        monkeypatch.setattr(manager, "_submit_gateway_payload", submit)
        monkeypatch.setattr(adapter, "send_progress_placeholder", placeholder)
        manager._delivery_worker.start()
        try:
            assert manager.route_message(IncomingMessage(
                "feishu", "ou_actor", "/stop", "stop-initial", conversation_id="oc_same",
            ))
            assert placeholder_started.wait(5)
            assert reply.store.terminal_receipt("first-target")["disposition"] == "discarded"
            assert manager.route_message(IncomingMessage(
                "feishu", "ou_actor", "/stop", "stop-followup", conversation_id="oc_same",
            ))
            assert second_stop.wait(5)
            assert not release_placeholder.is_set()
        finally:
            release_placeholder.set()
            manager._delivery_worker.stop()

    def test_late_stop_target_placeholder_is_cleaned_after_reopening_the_store(self, tmp_path: Path) -> None:
        store = GatewayReplyDeliveryStore(tmp_path)
        scope = PendingGatewayReply("old-turn", "feishu", "ou_actor", "", conversation_id="oc_chat:thread:topic")
        assert store.discard_interrupted(scope)
        unrelated = replace(scope, message_id="other-source", conversation_id="oc_chat:thread:other",
                            progress_handle="other-source:reaction")
        assert not store.attach_interrupted_placeholder(unrelated)
        late = replace(scope, message_id="old-source", progress_handle="old-source:reaction")
        assert store.put_if_absent(late) == (None, False)
        assert store.attach_interrupted_placeholder(late)
        reopened = GatewayReplyDeliveryStore(tmp_path)
        seen = []
        worker = GatewayReplyDeliveryWorker(
            reopened,
            poll_response=lambda _pending: pytest.fail("cancelled watcher performed a Gateway poll"),
            deliver_response=lambda _pending, _text: pytest.fail("cancelled watcher sent a final reply"),
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                cleanup_interrupted=lambda record: (seen.append(record.progress_handle) is None, True),
            ),
        )
        assert worker.run_once() == 0
        assert seen == ["old-source:reaction"]
        assert reopened.terminal_receipt("old-turn")["cleanup_status"] == "completed"
        assert reopened.pending() == []

    def test_stop_cleans_card_confirmed_after_inflight_post_returns(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_py_agent.agent.adapter import feishu

        store = GatewayReplyDeliveryStore(tmp_path)
        provider_entered = threading.Event()
        release_provider = threading.Event()
        recalled = []
        adapter = SimpleNamespace(_get_tenant_access_token=lambda: "test-token")
        record = PendingGatewayReply("turn", "feishu", "ou_actor", "om_source", conversation_id="oc_chat:thread:topic",
                                     progress_draft={"render_kind": "card"})

        def provider(method, path, _body, _token):
            assert (method, path) == ("POST", "/im/v1/messages/om_source/reply")
            provider_entered.set()
            assert release_provider.wait(10)
            return {"code": 0, "data": {"message_id": "om_late_card"}}

        def deliver(pending, _text):
            return feishu.FeishuAdapter.start_progress_message(
                adapter, pending.user_id, "", reply_to=pending.message_id,
                idempotency_key=pending.dispatch["message_key"], render_kind="card", card={"elements": []},
            )

        def cleanup(pending):
            recalled.append(pending.interrupted_card_id)
            return True, True

        monkeypatch.setattr(feishu, "_feishu_msg_api", provider)
        worker = GatewayReplyDeliveryWorker(
            store, poll_response=lambda _record: None, deliver_response=lambda *_args: False,
            deliver_progress=deliver, receipt_callbacks=GatewayReplyReceiptCallbacks(cleanup_interrupted=cleanup),
        )
        worker.enqueue(record)
        claimed = store.claim(record, owner=worker._claim_owner, now=time.time(), ttl=60)
        thread = threading.Thread(target=worker._dispatch_message, args=(claimed, "draft", ("progress:0", 1)))
        thread.start()
        try:
            assert provider_entered.wait(5)
            worker.discard_interrupted(replace(record, message_id="", progress_draft={}))
            receipt = store.terminal_receipt("turn")
            assert receipt["effect_outcome"] == "unknown"
            assert receipt["disposition"] == "discarded"
            assert not recalled
        finally:
            release_provider.set()
            thread.join(5)
        assert not thread.is_alive()
        assert store.terminal_receipt("turn")["interrupted_card_id"] == "om_late_card"
        assert worker.run_once() == 0
        assert recalled == ["om_late_card"]
        assert store.terminal_receipt("turn")["progress_card_recalled"] is True

    def test_stop_fences_progress_patch_after_token_fetch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_py_agent.agent.adapter import feishu

        store = GatewayReplyDeliveryStore(tmp_path)
        getting_token = threading.Event()
        release_token = threading.Event()
        provider_attempts = []
        record = PendingGatewayReply("turn", "feishu", "ou_actor", "om_source", conversation_id="oc_chat",
                                     progress_draft={"render_kind": "card", "display_message_id": "om_card"})

        def token():
            getting_token.set()
            assert release_token.wait(10)
            return "test-token"

        def deliver(_pending, _text):
            return feishu.FeishuAdapter.edit_progress_message(
                SimpleNamespace(_get_tenant_access_token=token), "om_card", "", render_kind="card", card={"elements": []},
            )

        monkeypatch.setattr(feishu, "_feishu_msg_api", lambda *args: provider_attempts.append(args) or {"code": 0})
        worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _record: None, deliver_response=lambda *_args: False,
                                            deliver_progress=deliver)
        worker.enqueue(record)
        claimed = store.claim(record, owner=worker._claim_owner, now=time.time(), ttl=60)
        thread = threading.Thread(target=worker._dispatch_message, args=(claimed, "draft", ("progress:0", 1)))
        thread.start()
        try:
            assert getting_token.wait(5)
            worker.discard_interrupted(replace(record, message_id="", progress_draft={}))
            assert store.terminal_receipt("turn")["disposition"] == "discarded"
        finally:
            release_token.set()
            thread.join(5)
        assert not thread.is_alive()
        assert provider_attempts == []

    def test_stop_terminal_unknown_closes_as_durable_unknown(
        self,
        tmp_path: Path,
    ) -> None:
        manager = ChannelManager(
            gateway_port=8420,
            delivery_state_dir=tmp_path / "delivery",
        )
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="/stop",
            message_id="m-stop-unknown",
            conversation_id="oc_chat1",
        )
        submission = GatewayAskSubmission(
            request_id="",
            status="control",
            kind="stop",
            ok=False,
            message="停止操作的最终结果无法确认。",
            delivery_status="unknown",
            operation_id="gwctl-msg-stop-unknown",
            receipt_id="gwctl-msg-stop-unknown",
            control_state="terminal_unknown",
        )

        with patch.object(
            manager,
            "_submit_gateway_payload",
            return_value=submission,
        ), patch.object(
            dummy,
            "send_progress_placeholder",
            return_value="typing-stop",
        ), patch.object(
            manager._reply_delivery,
            "_poll_control_receipt",
            return_value=GatewayControlReceiptResult(
                control_state="terminal_unknown",
                delivery_status="unknown",
                control_kind="stop",
            ),
        ), patch.object(dummy, "clear_progress_placeholder") as clear, patch.object(
            manager,
            "_discard_interrupted_reply",
        ) as discard:
            assert manager.route_message(msg) is True
            assert manager._delivery_worker.run_once() == 1

        discard.assert_not_called()
        clear.assert_called_once_with("ou_123", "typing-stop")
        assert manager._reply_delivery.store.pending() == []
        receipt = GatewayReplyDeliveryStore(
            tmp_path / "delivery"
        ).terminal_receipt("gwctl-msg-stop-unknown")
        assert receipt is not None
        assert receipt["request_id"] == ""
        assert receipt["disposition"] == "unknown"
        assert receipt["reason"] == "control_stop_terminal_unknown"

    def test_removed_btw_clear_is_not_sent_to_model(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="/btw-clear",
            message_id="m-control",
            conversation_id="oc_chat1",
        )

        with patch.object(
            manager,
            "_submit_gateway_payload",
            return_value=GatewayAskSubmission(
                "",
                "control",
                kind="steer",
                ok=False,
                message="用法：/btw 你的补充要求",
            ),
        ) as submit_ask, patch.object(
            manager, "_send_gateway_reply", return_value=True
        ):
            assert manager.route_message(msg) is True
            assert manager._delivery_worker.run_once() == 1

        submit_ask.assert_called_once()
        assert submit_ask.call_args.args[1].content == msg.content

    def test_route_falls_back_when_adapter_not_found(self) -> None:
        manager = ChannelManager()
        # 不注册任何适配器

        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="hello",
            message_id="m1",
        )

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request") as mock_urlopen:
            mock_resp = MagicMock()
            mock_resp.__enter__ = MagicMock(
                return_value=MagicMock(
                    read=MagicMock(return_value=b'{"request_id": "req_1"}')
                )
            )
            mock_resp.__exit__ = MagicMock(return_value=False)
            mock_urlopen.return_value = mock_resp

            result = manager.route_message(msg)
            assert result is False

    def test_route_sends_placeholder_then_finalizes_with_handle(self) -> None:
        """提交后发占位拿句柄,完成后把句柄+结果交给 finalize_response 原地更新(typing 流程接线)。"""
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        msg = IncomingMessage(channel="feishu", user_id="ou_123", content="hi", message_id="m1")

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request") as mock_urlopen:
            mock_resp = MagicMock()
            mock_resp.__enter__ = MagicMock(
                return_value=MagicMock(read=MagicMock(return_value=b'{"request_id": "req_1"}'))
            )
            mock_resp.__exit__ = MagicMock(return_value=False)
            mock_urlopen.return_value = mock_resp

            with patch.object(manager, "_poll_gateway_once", return_value="答案"), \
                 patch.object(dummy, "send_progress_placeholder", return_value="om_card") as ph, \
                patch.object(dummy, "finalize_response", return_value=True) as fin:
                assert manager.route_message(msg) is True
                assert manager._delivery_worker.run_once() == 2
                ph.assert_called_once_with("ou_123", "m1")  # 提交后立即给"处理中"反馈(带消息id供贴reaction)
                fin.assert_called_once()
                # 把占位句柄 + 最终结果交给 finalize_response 原地更新
                assert fin.call_args.args[1] == "om_card"
                assert fin.call_args.args[2].content == "答案"

    def test_final_reply_never_exposes_internal_tool_protocol_or_host_path(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou_123",
            content="发我",
            message_id="m1",
        )
        raw = (
            "报告已经整理好，文件位于 /root/private/report.pdf。\n"
            '[TOOL_CALL]\n{"tool":"send_message","target":"ou_123"}\n[/TOOL_CALL]'
        )

        with patch.object(dummy, "finalize_response", return_value=True) as finalize:
            assert manager._send_gateway_reply(msg, "gw-1", raw, "typing") is True

        outgoing = finalize.call_args.args[2]
        # 对外通道脱敏过宿主绝对路径时，整条消息末尾统一附一次说明。
        assert outgoing.content == f"报告已经整理好，文件位于 report.pdf。\n\n{HOST_PATH_REDACTION_NOTE}"
        assert "TOOL_CALL" not in outgoing.content
        assert "/root/private" not in outgoing.content
        assert outgoing.metadata["projection_status"] == "internal_protocol_removed"

    def test_progress_and_final_use_distinct_stable_provider_idempotency_keys(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        pending = PendingGatewayReply(
            request_id="req-7",
            channel="feishu",
            user_id="ou_7",
            message_id="om_7",
            conversation_id="oc_7",
            progress_cursor=3,
        )

        with patch.object(dummy, "finalize_response", return_value=True) as finalize:
            assert manager._deliver_gateway_progress(pending, "第一批进度") is True
            assert manager._deliver_gateway_reply(pending, "最终回复") is True
            assert manager._deliver_gateway_progress(pending, "第一批进度") is True

        keys = [
            call.args[2].metadata["delivery_idempotency_key"]
            for call in finalize.call_args_list
        ]
        assert keys == [
            "gateway-reply:om_7:req-7:progress:3",
            "gateway-reply:om_7:req-7:final",
            "gateway-reply:om_7:req-7:progress:3",
        ]
        assert keys[0] != keys[1]

    def test_maybe_download_media_injects_path(self, tmp_path) -> None:
        """入站带 media → fetch_media_to 下载,content 注入路径(供 agent 看图/读文件)。"""
        from types import SimpleNamespace
        manager = ChannelManager(gateway_port=8420)
        manager._inbound_media_agent = SimpleNamespace(home_paths=SimpleNamespace(root=tmp_path),
            config=SimpleNamespace(gateway_per_user_owner_scoping=True))
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        dummy.workspace_root = Path("/tmp/wsroot")
        def download(_message_id, _media, destination):
            from agent_py_agent.agent.common.nofollow_fs import write_bytes_atomic_beneath
            from agent_py_agent.tests.test_feishu_native_images import image_bytes
            write_bytes_atomic_beneath(destination, ('om_1-img.png',), image_bytes())
            return 'om_1-img.png'
        dummy.fetch_media_to = MagicMock(side_effect=download)
        manager.register_adapter(dummy)
        msg = IncomingMessage(channel="feishu", user_id="ou_1", content="[图片]",
                              message_id="om_1", metadata={"media": {"image_key": "k"}})
        manager._maybe_download_media(msg)
        dummy.fetch_media_to.assert_called_once()
        assert "已下载到" in msg.content

    def test_maybe_download_media_skips_without_media(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        dummy.fetch_media_to = MagicMock()
        manager.register_adapter(dummy)
        msg = IncomingMessage(channel="feishu", user_id="ou_1", content="纯文本", message_id="om_1")
        manager._maybe_download_media(msg)
        dummy.fetch_media_to.assert_not_called()  # 无 media → 跳过
        assert msg.content == "纯文本"


# 函数用途: 生成"迟到答案"的两个钩子：轮询超过 65 次且主线程放行（answer_allowed）后才给答案，送达时置位 delivered；
#   10 秒安全网只针对"route 阻塞等待送达"这类回归，让用例有界失败而不是挂起。返回 (late_poll, finalize, 计数字典)。
def _late_answer_hooks(delivered: threading.Event, answer_allowed: threading.Event):
    polls = {"count": 0, "first_at": 0.0}

    def late_poll(_pending: PendingGatewayReply, interval: float) -> str | None:
        assert interval == 0.0
        polls["count"] += 1
        polls["first_at"] = polls["first_at"] or time.monotonic()
        allowed = answer_allowed.is_set() or time.monotonic() - polls["first_at"] > 10.0
        return "超过旧等待窗后的真实答案" if polls["count"] > 65 and allowed else None

    def finalize(_user_id: str, _handle: str, outgoing: OutgoingMessage) -> bool:
        assert outgoing.content == "超过旧等待窗后的真实答案"
        delivered.set()
        return True

    return late_poll, finalize, polls


class TestChannelManagerDurableDelivery:
    """通道回调只提交；长结果由可恢复 worker 最终且只回送一次。"""

    @staticmethod
    def _message() -> IncomingMessage:
        return IncomingMessage(
            channel="feishu",
            user_id="ou_late",
            content="做一个长任务",
            message_id="om_late",
            conversation_id="oc_late",
        )

    def test_route_returns_immediately_and_worker_keeps_polling_past_sixty_misses(self, tmp_path: Path) -> None:
        manager = ChannelManager(
            gateway_port=8420,
            delivery_state_dir=tmp_path / "deliveries",
            delivery_poll_interval=0.01,
        )
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        delivered, answer_allowed = threading.Event(), threading.Event()
        late_poll, finalize, polls = _late_answer_hooks(delivered, answer_allowed)
        with patch.object(
            manager,
            "_submit_gateway_payload",
            return_value=GatewayAskSubmission("req_late"),
        ), \
             patch.object(manager, "_poll_gateway_once", side_effect=late_poll), \
             patch.object(manager._reply_delivery, "_poll_progress", return_value=([], 0)), \
             patch.object(dummy, "finalize_response", side_effect=finalize) as finalizer:
            manager.start_all()
            try:
                assert manager.route_message(self._message()) is True
                # route 只登记入口并唤醒 worker：返回时答案还被扣着，不可能已送达。
                # 原来的"耗时 < 0.1 秒"是墙钟代理，满载下入口落盘（含 fsync）就能超过它。
                assert not delivered.is_set() and finalizer.call_count == 0
                answer_allowed.set()
                # 每次轮询都要持久领取、释放（含 fsync），慢 runner 上 65 次轮询可超过 2 秒；送达即返回。
                assert delivered.wait(30.0)
                # 旧实现约 60 次轮询后发一条假超时并永远丢掉真结果；现在没有这个终止窗。
                assert polls["count"] > 60
                assert finalizer.call_count == 1
                time.sleep(0.05)
                assert finalizer.call_count == 1
            finally:
                # 失败时也要趁补丁还在就停线程；否则泄漏的投递线程会轮询真实 8420 端口并写盘，污染后续用例。
                answer_allowed.set()
                manager.stop_all()

    def test_reply_poll_uses_inbound_owner_identity_and_only_returns_public_error(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        pending = PendingGatewayReply(
            "req_failed",
            "feishu",
            "ou_private",
            "om_1",
            conversation_id="oc_private",
        )
        response = MagicMock()
        response.status = 200
        response.read.return_value = (
            b'{"ok":false,"error_code":"GATEWAY_WORKER_UNHANDLED_ERROR",'
            b'"error":"\\u4efb\\u52a1\\u5904\\u7406\\u5931\\u8d25\\uff0c\\u8bf7\\u7a0d\\u540e\\u91cd\\u8bd5\\u3002"}'
        )
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=response) as urlopen:
            text = manager._poll_gateway_once(pending, interval=0.0)

        request = urlopen.call_args.args[0]
        assert request.get_header("X-user-id") == "ou_private"
        assert request.get_header("X-channel") == "feishu"
        assert "执行未成功完成" in text
        assert "GATEWAY_WORKER_UNHANDLED_ERROR" in text
        assert "unknown" not in text and "ou_private" not in text

    def test_restart_recovers_pre_post_ingress_then_deduplicates_completed_delivery(
        self,
        tmp_path: Path,
    ) -> None:
        state_dir = tmp_path / "deliveries"
        first = ChannelManager(delivery_state_dir=state_dir, delivery_poll_interval=0.01)
        first_adapter = DummyAdapter()
        first_adapter.adapter_name = "feishu"
        first.register_adapter(first_adapter)
        with patch.object(
            first,
            "_submit_gateway_payload",
            return_value=GatewayAskSubmission("req_restart"),
        ) as submit:
            # 模拟回调落盘后、worker POST 前进程退出。
            assert first.route_message(self._message()) is True
            submit.assert_not_called()
        assert len(first._delivery_worker.store.pending()) == 1
        assert first._reply_delivery.store.pending() == []

        second = ChannelManager(delivery_state_dir=state_dir, delivery_poll_interval=0.01)
        second_adapter = DummyAdapter()
        second_adapter.adapter_name = "feishu"
        second.register_adapter(second_adapter)
        delivered = threading.Event()
        with patch.object(
            second,
            "_submit_gateway_payload",
            return_value=GatewayAskSubmission("req_restart"),
        ) as submit, patch.object(second, "_poll_gateway_once", return_value="恢复后的答案") as poll, \
             patch.object(second._reply_delivery, "_poll_progress", return_value=([], 0)), \
             patch.object(second_adapter, "finalize_response", return_value=True) as finalizer:
            finalizer.side_effect = lambda *_args: delivered.set() or True
            try:
                second.start_all()
                assert delivered.wait(1.0)
            finally:
                second.stop_all()
            submit.assert_called_once()
            poll.assert_called()
            finalizer.assert_called_once()
            outgoing = finalizer.call_args.args[2]
            assert outgoing.metadata["gateway_request_id"] == "req_restart"
        assert second._reply_delivery.store.pending() == []

        # sent receipt 跨重启去重；第三个进程不会再轮询，更不会再发送。
        third = ChannelManager(delivery_state_dir=state_dir, delivery_poll_interval=0.01)
        third_adapter = DummyAdapter()
        third_adapter.adapter_name = "feishu"
        third.register_adapter(third_adapter)
        with patch.object(third, "_poll_gateway_once") as poll, patch.object(
            third_adapter, "finalize_response"
        ) as finalizer, patch.object(third, "_submit_gateway_payload") as submit:
            third.start_all()
            time.sleep(0.05)
            third.stop_all()
            poll.assert_not_called()
            finalizer.assert_not_called()
            submit.assert_not_called()

    @staticmethod
    def _pending(*, watch_kind: str = "input_receipt") -> PendingGatewayReply:
        return PendingGatewayReply(
            request_id="stable-input-1",
            channel="feishu",
            user_id="ou-1",
            message_id="om-1",
            conversation_id="oc-1",
            progress_handle="typing-1",
            watch_kind=watch_kind,
            created_at=10.0,
        )

    def test_submission_keeps_gateway_input_disposition_fields(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou-1",
            content="补充要求",
            message_id="om-1",
            conversation_id="oc-1",
        )
        response = MagicMock()
        response.read.return_value = (
            b'{"request_id":"stable-input-1","status":"delivery_unknown",'
            b'"disposition":"active_turn_input","delivery_status":"unknown",'
            b'"input_state":"active_pending","target_turn_id":"turn-9"}'
        )
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=response):
            submission = manager._submit_gateway_ask(msg)

        assert submission == GatewayAskSubmission(
            request_id="stable-input-1",
            status="delivery_unknown",
            disposition="active_turn_input",
            delivery_status="unknown",
            input_state="active_pending",
            target_turn_id="turn-9",
        )

    def test_submission_keeps_independent_control_receipt_identity(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou-1",
            content="/btw 补充要求",
            message_id="om-control-1",
            conversation_id="oc-1",
        )
        response = MagicMock()
        response.read.return_value = (
            b'{"request_id":"turn-9","status":"control","kind":"steer",'
            b'"delivery_status":"unknown","operation_id":"gwctl-msg-abc",'
            b'"receipt_id":"gwctl-msg-abc","control_state":"completed"}'
        )
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=response):
            submission = manager._submit_gateway_ask(msg)

        assert submission.request_id == "turn-9"
        assert submission.operation_id == "gwctl-msg-abc"
        assert submission.receipt_id == "gwctl-msg-abc"
        assert submission.control_state == "completed"

    def test_unknown_btw_handoff_is_keyed_by_operation_not_target_turn(
        self,
        tmp_path: Path,
    ) -> None:
        manager = ChannelManager(
            gateway_port=8420,
            delivery_state_dir=tmp_path / "delivery",
        )
        dummy = DummyAdapter()
        dummy.adapter_name = "feishu"
        manager.register_adapter(dummy)
        msg = IncomingMessage(
            channel="feishu",
            user_id="ou-1",
            content="/btw 补充要求",
            message_id="om-control-1",
            conversation_id="oc-1",
            metadata={"feishu_chat_type": "group", "feishu_chat_id": "oc-group"},
        )
        submission = GatewayAskSubmission(
            request_id="turn-9",
            status="control",
            kind="steer",
            ok=False,
            message="控制操作的最终结果无法确认。",
            delivery_status="unknown",
            operation_id="gwctl-msg-operation-1",
            receipt_id="gwctl-msg-operation-1",
            control_state="completed",
        )

        with patch.object(
            manager,
            "_submit_gateway_payload",
            return_value=submission,
        ), patch.object(
            dummy,
            "send_progress_placeholder",
            return_value="typing-control",
        ), patch.object(
            manager._reply_delivery,
            "_poll_control_receipt",
            return_value=None,
        ):
            assert manager.route_message(msg) is True
            assert manager._delivery_worker.run_once() == 1

        pending = manager._reply_delivery.store.pending()
        assert len(pending) == 1
        assert pending[0].watch_kind == "control_receipt"
        assert pending[0].request_id == "turn-9"
        assert pending[0].stable_id == "gwctl-msg-operation-1"
        assert pending[0].conversation_id == "oc-1"
        assert pending[0].channel_chat_type == "group"
        assert pending[0].channel_chat_id == "oc-group"

        second = replace(
            pending[0],
            operation_id="gwctl-msg-operation-2",
            receipt_id="gwctl-msg-operation-2",
            claim_epoch=0,
        )
        assert manager._reply_delivery.store.put_if_absent(second) == (second, True)
        assert {item.stable_id for item in manager._reply_delivery.store.pending()} == {
            "gwctl-msg-operation-1",
            "gwctl-msg-operation-2",
        }
        assert len(list((tmp_path / "delivery" / "pending").glob("*.json"))) == 2

        first_control = next(
            item
            for item in manager._reply_delivery.store.pending()
            if item.stable_id == "gwctl-msg-operation-1"
        )
        claimed = manager._reply_delivery.store.claim(
            first_control,
            owner="process-a",
            now=time.time(),
            ttl=10.0,
        )
        assert claimed is not None
        assert manager._reply_delivery.store.mark_terminal_claimed(
            claimed,
            owner="process-a",
            epoch=claimed.claim_epoch,
            disposition="sent",
        )
        assert manager._reply_delivery.store.was_sent("gwctl-msg-operation-1")
        assert not manager._reply_delivery.store.was_sent("turn-9")
        assert [
            item.stable_id for item in manager._reply_delivery.store.pending()
        ] == ["gwctl-msg-operation-2"]

    def test_control_receipt_unknown_waits_then_completed_result_updates_placeholder(
        self,
    ) -> None:
        store = GatewayReplyDeliveryStore(None)
        delivered: list[tuple[str, str]] = []
        states = iter(
            (
                GatewayControlReceiptResult(
                    control_state="terminal_unknown",
                    delivery_status="unknown",
                ),
                GatewayControlReceiptResult(
                    control_state="completed",
                    delivery_status="accepted",
                    message="已补充到当前任务。",
                ),
            )
        )
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=lambda _record: pytest.fail("must not poll task result"),
            deliver_response=lambda record, text: delivered.append(
                (record.stable_id, text)
            )
            is None,
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                poll_control=lambda _record: next(states)
            ),
        )
        pending = PendingGatewayReply(
            request_id="turn-9",
            operation_id="gwctl-msg-operation-1",
            receipt_id="gwctl-msg-operation-1",
            control_kind="steer",
            channel="feishu",
            user_id="ou-1",
            message_id="om-control-1",
            conversation_id="oc-1",
            progress_handle="typing-control",
            watch_kind="control_receipt",
        )
        worker.enqueue(pending)

        assert worker.run_once() == 0
        assert store.pending()[0].stable_id == "gwctl-msg-operation-1"
        assert worker.run_once() == 1
        assert delivered == [
            ("gwctl-msg-operation-1", "已补充到当前任务。")
        ]
        assert store.pending() == []
        receipt = store.terminal_receipt("gwctl-msg-operation-1")
        assert receipt is not None
        assert receipt["request_id"] == "turn-9"
        assert receipt["operation_id"] == "gwctl-msg-operation-1"

    def test_control_receipt_first_binds_target_then_quarantines_drift(
        self,
        tmp_path: Path,
    ) -> None:
        store = GatewayReplyDeliveryStore(tmp_path / "delivery")
        cleared: list[str] = []
        states = iter(
            (
                GatewayControlReceiptResult(
                    control_state="completed",
                    delivery_status="unknown",
                    target_turn_id="turn-9",
                    control_kind="steer",
                ),
                GatewayControlReceiptResult(
                    control_state="completed",
                    delivery_status="accepted",
                    message="错误目标不应送达",
                    target_turn_id="turn-other",
                    control_kind="steer",
                ),
            )
        )
        deliver = MagicMock()
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=lambda _record: pytest.fail("must not poll task result"),
            deliver_response=deliver,
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                poll_control=lambda _record: next(states),
                clear_placeholder=lambda record: cleared.append(
                    record.progress_handle
                ),
            ),
        )
        original = PendingGatewayReply(
            request_id="",
            operation_id="gwctl-msg-bind-later",
            receipt_id="gwctl-msg-bind-later",
            control_kind="steer",
            channel="feishu",
            user_id="ou-1",
            message_id="om-control-bind",
            conversation_id="oc-1",
            progress_handle="typing-bind",
            watch_kind="control_receipt",
        )
        worker.enqueue(original)

        assert worker.run_once() == 0
        bound = GatewayReplyDeliveryStore(tmp_path / "delivery").pending()[0]
        assert bound.request_id == "turn-9"
        assert bound.stable_id == "gwctl-msg-bind-later"
        assert bound.claim_owner == ""
        replay, created = store.put_if_absent(original)
        assert (replay, created) == (bound, False)
        assert worker.run_once() == 0

        deliver.assert_not_called()
        assert cleared == ["typing-bind"]
        assert store.pending() == []
        receipt = store.terminal_receipt("gwctl-msg-bind-later")
        assert receipt is not None
        assert receipt["request_id"] == "turn-9"
        assert receipt["disposition"] == "quarantined"
        assert receipt["reason"] == "control_receipt_target_conflict"

    def test_control_receipt_poll_uses_operation_id_and_validates_target(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        pending = PendingGatewayReply(
            request_id="turn-9",
            operation_id="gwctl-msg-operation-1",
            receipt_id="gwctl-msg-operation-1",
            control_kind="steer",
            channel="feishu",
            user_id="ou-1",
            message_id="om-control-1",
            conversation_id="oc-1",
            channel_chat_type="group",
            channel_chat_id="oc-group",
            watch_kind="control_receipt",
        )
        response = MagicMock()
        response.read.return_value = (
            b'{"request_id":"turn-9","operation_id":"gwctl-msg-operation-1",'
            b'"receipt_id":"gwctl-msg-operation-1","control_state":"completed",'
            b'"delivery_status":"accepted","message":"ok"}'
        )
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=response) as urlopen:
            result = manager._poll_gateway_control_receipt(pending)

        request = urlopen.call_args.args[0]
        assert request.full_url.endswith(
            "/control-status/gwctl-msg-operation-1"
        )
        assert not request.full_url.endswith("/control-status/turn-9")
        assert request.get_header("X-user-id") == "ou-1"
        assert request.get_header("X-channel") == "feishu"
        assert request.get_header("X-conversation-id") == "oc-1"
        assert request.get_header("X-channel-chat-type") == "group"
        assert request.get_header("X-channel-chat-id") == "oc-group"
        assert result == GatewayControlReceiptResult(
            control_state="completed",
            delivery_status="accepted",
            message="ok",
            target_turn_id="turn-9",
        )

    def test_submission_rejects_conflicting_structured_input_state(self) -> None:
        with pytest.raises(ValueError, match="conflicts with input_state"):
            _gateway_submission_watch_kind(
                GatewayAskSubmission(
                    request_id="stable-input-1",
                    status="steered",
                    disposition="queued",
                    delivery_status="accepted",
                    input_state="consumed",
                    target_turn_id="turn-9",
                )
            )

    def test_store_put_if_absent_and_cas_reject_route_conflicts(
        self,
        tmp_path: Path,
    ) -> None:
        state_dir = tmp_path / "delivery"
        store = GatewayReplyDeliveryStore(state_dir)
        record = self._pending()

        current, created = store.put_if_absent(record)
        assert (current, created) == (record, True)
        replay, created = store.put_if_absent(replace(record, created_at=20.0))
        assert (replay, created) == (record, False)
        with pytest.raises(ValueError, match="route conflict"):
            store.put_if_absent(replace(record, user_id="ou-other"))

        result_watcher = replace(record, watch_kind="request_result")
        assert store.compare_and_swap(record, result_watcher) is True
        with pytest.raises(ValueError, match="route conflict"):
            store.compare_and_swap(
                result_watcher,
                replace(result_watcher, watch_kind="input_receipt"),
            )
        assert store.put_if_absent(record) == (result_watcher, False)
        assert store.compare_and_swap(record, replace(record, progress_cursor=4)) is False
        assert store.pending() == [result_watcher]
        assert GatewayReplyDeliveryStore(state_dir).pending() == [result_watcher]
        with pytest.raises(ValueError, match="route conflict"):
            store.compare_and_swap(
                result_watcher,
                replace(result_watcher, conversation_id="oc-other"),
            )
        with pytest.raises(ValueError, match="route conflict"):
            store.compare_and_swap(
                result_watcher,
                replace(result_watcher, channel_chat_id="oc-other-group"),
            )

    def test_input_watcher_waits_then_cas_switches_to_same_result_id(self) -> None:
        store = GatewayReplyDeliveryStore(None)
        states = iter(("pending", "queued"))
        final = {"value": None}
        delivered: list[tuple[str, str]] = []
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=lambda record: final["value"],
            deliver_response=lambda record, text: delivered.append(
                (record.request_id, text)
            )
            is None,
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                poll_input=lambda _record: next(states)
            ),
        )
        worker.enqueue(self._pending())

        assert worker.run_once() == 0
        waiting = store.pending()[0]
        assert waiting.watch_kind == "input_receipt"
        assert waiting.claim_owner == ""
        assert waiting.claim_epoch == 0
        assert worker.run_once() == 0
        switched = store.pending()[0]
        assert switched.request_id == "stable-input-1"
        assert switched.watch_kind == "request_result"

        final["value"] = "排队任务的最终回复"
        assert worker.run_once() == 1
        assert delivered == [("stable-input-1", "排队任务的最终回复")]
        assert store.pending() == []

    def test_terminal_unknown_clears_placeholder_and_writes_durable_unknown(
        self,
        tmp_path: Path,
    ) -> None:
        store = GatewayReplyDeliveryStore(tmp_path / "delivery")
        cleared: list[tuple[str, str]] = []
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=lambda _record: pytest.fail("must not poll result"),
            deliver_response=lambda _record, _text: pytest.fail("must not deliver"),
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                poll_input=lambda _record: "terminal_unknown",
                clear_placeholder=lambda record: cleared.append(
                    (record.user_id, record.progress_handle)
                ),
            ),
        )
        worker.enqueue(self._pending())

        assert worker.run_once() == 0
        assert cleared == [("ou-1", "typing-1")]
        assert store.pending() == []
        receipt = GatewayReplyDeliveryStore(tmp_path / "delivery").terminal_receipt(
            "stable-input-1"
        )
        assert receipt is not None
        assert receipt["disposition"] == "unknown"
        assert receipt["reason"] == "active_turn_input_terminal_unknown"

    def test_consumed_input_discards_watcher_and_clears_placeholder(self) -> None:
        store = GatewayReplyDeliveryStore(None)
        cleared: list[tuple[str, str]] = []
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=lambda _record: pytest.fail("must not poll result"),
            deliver_response=lambda _record, _text: pytest.fail("must not deliver"),
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                poll_input=lambda _record: "consumed",
                clear_placeholder=lambda record: cleared.append(
                    (record.user_id, record.progress_handle)
                ),
            ),
        )
        worker.enqueue(self._pending())

        assert worker.run_once() == 0
        assert cleared == [("ou-1", "typing-1")]
        assert store.pending() == []
        assert store.was_sent("stable-input-1") is True

    def test_input_watcher_treats_transient_poll_error_as_wait(self) -> None:
        store = GatewayReplyDeliveryStore(None)
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=lambda _record: pytest.fail("must not poll result"),
            deliver_response=lambda _record, _text: pytest.fail("must not deliver"),
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                poll_input=MagicMock(
                    side_effect=OSError("temporary disconnect")
                )
            ),
        )
        worker.enqueue(self._pending())

        assert worker.run_once() == 0
        waiting = store.pending()[0]
        assert waiting.request_id == "stable-input-1"
        assert waiting.watch_kind == "input_receipt"
        assert waiting.claim_owner == ""
        assert waiting.claim_epoch == 0

    @pytest.mark.parametrize(
        ("status_code", "reason"),
        [
            (401, "gateway_result_auth_http_401"),
            (400, "gateway_result_config_http_400"),
        ],
    )
    def test_reply_poll_auth_or_config_error_is_typed_quarantine(
        self,
        status_code: int,
        reason: str,
    ) -> None:
        manager = ChannelManager(gateway_port=8420)
        error = urllib.error.HTTPError(
            "http://127.0.0.1:8420/result/stable-input-1",
            status_code,
            "rejected",
            hdrs=None,
            fp=None,
        )

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", side_effect=error), pytest.raises(
            GatewayReplyQuarantineError,
            match=reason,
        ):
            manager._poll_gateway_once(
                replace(self._pending(), watch_kind="request_result"),
                interval=0.0,
            )

    def test_typed_reply_quarantine_clears_placeholder_without_user_message(self) -> None:
        store = GatewayReplyDeliveryStore(None)
        cleared: list[str] = []
        deliver = MagicMock()
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=MagicMock(
                side_effect=GatewayReplyQuarantineError(
                    "gateway_result_config_http_400"
                )
            ),
            deliver_response=deliver,
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                clear_placeholder=lambda record: cleared.append(
                    record.progress_handle
                )
            ),
        )
        worker.enqueue(self._pending(watch_kind="request_result"))

        assert worker.run_once() == 0
        deliver.assert_not_called()
        assert cleared == ["typing-1"]
        assert store.pending() == []
        receipt = store.terminal_receipt("stable-input-1")
        assert receipt is not None
        assert receipt["disposition"] == "quarantined"
        assert receipt["reason"] == "gateway_result_config_http_400"

    # LLM: G2b 拒绝路径：auth 类隔离（401/403、以及 /input-status 与 /result 的无凭据 404）与其它隔离
    #   语义不同——必须给用户一句可见原因，否则 G2b 打开后用户会一句话都收不到。判据是构造时按状态码 +
    #   error_code 定的结构化 category，不做原因字符串匹配；这里按端点逐个覆盖。
    # 函数用途: 断言各类鉴权隔离都会给用户一条失败回复，同时照常清占位并写 quarantined 终态。
    @pytest.mark.parametrize(
        ("endpoint", "status_code", "denial_code"),
        [
            # /result 403 带码：G2b 拒绝的常见形态
            ("result", 403, "LOCAL_CREDENTIAL_REQUIRED"),
            # /input-status 403 带码：同上，换端点
            ("input_status", 403, "LOCAL_CREDENTIAL_REQUIRED"),
            # 401 不带码：没有结构化原因码时仍要回用户一句（走通用鉴权文案）
            ("progress", 401, ""),
            # /input-status 与 /result 在"没带凭据"时回 404 且带码——这两个才是 G2b 下真正会遇到的形态，
            # 必须逐个钉住，否则它们会静默丢消息（本轮修的就是这条）。
            ("input_status", 404, "LOCAL_CREDENTIAL_REQUIRED"),
            ("result", 404, "LOCAL_CREDENTIAL_REQUIRED"),
        ],
    )
    def test_auth_quarantine_sends_visible_failure_reply(
        self, endpoint: str, status_code: int, denial_code: str
    ) -> None:
        from agent_py_agent.agent.adapter.manager import (
            _gateway_poll_quarantine_category,
            _gateway_poll_quarantine_reason,
        )

        reason = _gateway_poll_quarantine_reason(endpoint, status_code, denial_code)
        category = _gateway_poll_quarantine_category(status_code, denial_code)
        store = GatewayReplyDeliveryStore(None)
        cleared: list[str] = []
        deliver = MagicMock(return_value=True)
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=MagicMock(
                side_effect=GatewayReplyQuarantineError(reason, denial_code, category)
            ),
            deliver_response=deliver,
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                clear_placeholder=lambda record: cleared.append(
                    record.progress_handle
                )
            ),
        )
        worker.enqueue(self._pending(watch_kind="request_result"))

        assert worker.run_once() == 0
        deliver.assert_called_once()
        record, text = deliver.call_args[0]
        assert record.request_id == "stable-input-1"
        assert "重启" in text
        assert ("本机凭据无效或缺失" in text) is (denial_code == "LOCAL_CREDENTIAL_REQUIRED")
        assert "LOCAL_CREDENTIAL_REQUIRED" not in text
        assert cleared == ["typing-1"]
        receipt = store.terminal_receipt("stable-input-1")
        assert receipt is not None and receipt["disposition"] == "quarantined"
        assert receipt["reason"] == reason

    # LLM: 对照：不带码的 404 是"记录还没出现"这类 config 类隔离，不能当 auth——否则会在正常等待路径上
    #   给用户发一条假的鉴权失败提示。类别由 manager 的结构化判定给出，这里断言静默语义与改前一致。
    # 函数用途: 断言不带码 404 保持静默隔离（不发用户消息、清占位、写终态）。
    @pytest.mark.parametrize("endpoint", ["input_status", "result"])
    def test_plain_404_quarantine_stays_silent(self, endpoint: str) -> None:
        from agent_py_agent.agent.adapter.manager import (
            _gateway_poll_quarantine_category,
            _gateway_poll_quarantine_reason,
        )

        reason = _gateway_poll_quarantine_reason(endpoint, 404, "")
        category = _gateway_poll_quarantine_category(404, "")
        assert category == "config"
        store = GatewayReplyDeliveryStore(None)
        cleared: list[str] = []
        deliver = MagicMock(return_value=True)
        worker = GatewayReplyDeliveryWorker(
            store,
            poll_response=MagicMock(
                side_effect=GatewayReplyQuarantineError(reason, "", category)
            ),
            deliver_response=deliver,
            receipt_callbacks=GatewayReplyReceiptCallbacks(
                clear_placeholder=lambda record: cleared.append(
                    record.progress_handle
                )
            ),
        )
        worker.enqueue(self._pending(watch_kind="request_result"))

        assert worker.run_once() == 0
        deliver.assert_not_called()
        assert cleared == ["typing-1"]
        receipt = store.terminal_receipt("stable-input-1")
        assert receipt is not None and receipt["disposition"] == "quarantined"
        assert receipt["reason"] == reason

    def test_input_status_poll_uses_stable_id_and_trusted_owner(self) -> None:
        manager = ChannelManager(gateway_port=8420)
        response = MagicMock()
        response.read.return_value = b'{"input_state":"terminal_unknown"}'
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=response) as urlopen:
            state = manager._poll_gateway_input_receipt(self._pending())

        request = urlopen.call_args.args[0]
        assert request.full_url.endswith("/input-status/stable-input-1")
        assert request.get_header("X-user-id") == "ou-1"
        assert request.get_header("X-channel") == "feishu"
        assert state == "terminal_unknown"

    def test_restart_after_provider_accept_before_receipt_reuses_provider_key(
        self,
        tmp_path: Path,
    ) -> None:
        state_dir = tmp_path / "deliveries"
        provider_messages: dict[str, tuple[str, str]] = {}
        attempts: list[str] = []
        pending = PendingGatewayReply(
            request_id="req-provider-crash",
            channel="feishu",
            user_id="ou_late",
            message_id="om-provider-crash",
            conversation_id="oc-late",
        )
        first = ChannelManager(delivery_state_dir=state_dir)
        first_adapter = ProviderIdempotentDummyAdapter(
            provider_messages,
            attempts,
        )
        first_adapter.adapter_name = "feishu"
        first.register_adapter(first_adapter)
        first._reply_delivery.enqueue(pending)

        with patch.object(
            first,
            "_poll_gateway_once",
            return_value="崩溃点前平台已接收的回复",
        ), patch.object(
            first._reply_delivery, "_poll_progress", return_value=([], 0),
        ), patch.object(
            first._reply_delivery.store,
            "mark_terminal_claimed",
            side_effect=OSError("simulated receipt write crash"),
        ):
            assert first._reply_delivery.run_once() == 0

        second = ChannelManager(delivery_state_dir=state_dir)
        second_adapter = ProviderIdempotentDummyAdapter(
            provider_messages,
            attempts,
        )
        second_adapter.adapter_name = "feishu"
        second.register_adapter(second_adapter)
        stale_claim = second._reply_delivery.store.pending()[0]
        assert stale_claim.claim_owner
        assert second._reply_delivery.store.compare_and_swap(
            stale_claim,
            replace(stale_claim, claim_expires_at=0.0),
        )
        with patch.object(
            second,
            "_poll_gateway_once",
            return_value="崩溃点前平台已接收的回复",
        ), patch.object(second._reply_delivery, "_poll_progress", return_value=([], 0)):
            # 租约过期但旧进程仍存在时不得重发；模拟重启必须另外注入明确死亡事实。
            assert second._reply_delivery.run_once() == 0
            with patch("agent_py_agent.agent.adapter.delivery._dispatch_owner_live", return_value=False):
                assert second._reply_delivery.run_once() == 1

        assert attempts == [
            "gateway-reply:om-provider-crash:req-provider-crash:final",
            "gateway-reply:om-provider-crash:req-provider-crash:final",
        ]
        assert list(provider_messages.values()) == [
            ("ou_late", "崩溃点前平台已接收的回复")
        ]
        assert second._reply_delivery.store.pending() == []


# LLM: G2b 拒绝路径：/input-status 与 /result 在"没带凭据"时回 404 并带 LOCAL_CREDENTIAL_REQUIRED。
#   那个 404 不是"记录还没出现"，继续等待会永远等下去；带码必须按拒绝处理。真 404（不带码）照旧等待。
# 函数用途: 断言带本机凭据码的 404 不再被当成可等待状态。
def test_poll_http_wait_treats_credential_404_as_denial() -> None:
    from agent_py_agent.agent.adapter.manager import _gateway_poll_http_wait

    assert _gateway_poll_http_wait(404, "LOCAL_CREDENTIAL_REQUIRED") is False
    assert _gateway_poll_http_wait(404) is True
    assert _gateway_poll_http_wait(404, "") is True
    assert _gateway_poll_http_wait(404, "SOMETHING_ELSE") is True


# LLM: 端到端一点：/result 轮询拿到带码的 404 时，轮询入口把它翻成隔离异常（带同码），
#   而不是返回 None 继续等待——后者会让老客户端永远等下去。
# 函数用途: 断言带码 404 在真实轮询入口上变成带码隔离。
def test_result_poll_credential_404_becomes_typed_quarantine(tmp_path) -> None:
    from io import BytesIO

    from agent_py_agent.agent.adapter.delivery import GatewayReplyQuarantineError
    from agent_py_agent.agent.adapter.manager import ChannelManager

    manager = ChannelManager(gateway_port=18420)
    record = PendingGatewayReply(
        request_id="stable-input-404",
        channel="feishu",
        user_id="ou-1",
        message_id="om-1",
        conversation_id="oc-1",
        progress_handle="typing-1",
        created_at=10.0,
    )
    error = urllib.error.HTTPError(
        "http://127.0.0.1:18420/result/stable-input-404",
        404,
        "not found",
        hdrs=None,
        fp=BytesIO(b'{"error": "not_found", "error_code": "LOCAL_CREDENTIAL_REQUIRED"}'),
    )
    with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", side_effect=error):
        with pytest.raises(GatewayReplyQuarantineError) as caught:
            manager._poll_gateway_once(record, interval=0.0)
    assert caught.value.reason == "gateway_result_auth_http_404"
    assert caught.value.denial_code == "LOCAL_CREDENTIAL_REQUIRED"


def test_group_first_send_uses_live_topic_policy_and_replay_preserves_frozen_route(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.adapter.manager import configure_gateway_client
    from agent_py_agent.agent.gateway_parts import request_owner_binding
    from agent_py_agent.agent.gateway_parts.local_client_token import ensure_local_client_credential
    from agent_py_agent.agent.settings import live_switches
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.user_space.home_layout import home_paths

    clock = [0.0]
    monkeypatch.setattr(live_switches, '_monotonic', lambda: clock[0])
    path = tmp_path / 'agent_config.yaml'
    path.write_text('im_topic_aggregation_enabled: true\n', encoding='utf-8')
    host = SimpleNamespace(config=load_config(path), home_paths=home_paths(tmp_path))
    monkeypatch.setattr(request_owner_binding, 'bind_request_owner', lambda *_: {
        request_owner_binding.REQUEST_OWNER_KEY: {'owner_id': 'local/main'}, 'owner_id': 'local/main',
    })
    manager = ChannelManager(delivery_state_dir=tmp_path / 'delivery')
    ensure_local_client_credential(tmp_path)
    configure_gateway_client(manager, host)
    adapter = DummyAdapter()
    adapter.adapter_name = 'feishu'
    manager.register_adapter(adapter)
    original = IncomingMessage(channel='feishu', user_id='ou-1', content='first', message_id='om-1',
                               conversation_id='oc-1', metadata={'feishu_chat_type': 'group'})
    assert manager.route_message(original)
    [first] = manager._delivery_worker.store.records()
    assert first.metadata['reply_policy'] == 'thread'

    path.write_text('im_topic_aggregation_enabled: false\n', encoding='utf-8')
    clock[0] += live_switches.LIVE_CONFIG_MAX_STALENESS_SECONDS
    assert manager.route_message(original)
    assert manager._delivery_worker.store.records() == [first]
    assert not manager._delivery_worker.store.quarantine_records()
    assert manager.route_message(replace(original, message_id='om-2'))
    assert 'reply_policy' not in manager._delivery_worker.store.records()[-1].metadata
    assert not manager.route_message(replace(original, content='changed'))
    assert len(manager._delivery_worker.store.quarantine_records()) == 1


def test_progress_poll_uses_live_card_switch_for_first_delivery_only(tmp_path, monkeypatch):
    from io import BytesIO

    from agent_py_agent.agent.settings import live_switches
    from agent_py_agent.agent.settings.config import load_config

    clock = [0.0]
    monkeypatch.setattr(live_switches, '_monotonic', lambda: clock[0])
    path = tmp_path / 'agent_config.yaml'
    path.write_text('im_progress_cards_enabled: true\n', encoding='utf-8')
    manager = ChannelManager()
    client = manager._reply_poll_client
    client.config = load_config(path)
    monkeypatch.setattr(client, '_open', lambda *_args, **_kwargs: BytesIO(b'{"events":[],"next":1}'))
    pending = PendingGatewayReply(request_id='attempt1', channel='feishu', user_id='ou-1', message_id='om-1',
                                  conversation_id='oc-1', progress_handle='typing', created_at=1.0)
    assert client.poll_progress(pending).render_kind == 'card'
    old = replace(pending, progress_draft={'render_kind': 'card', 'message_id': 'sent-card'})
    path.write_text('im_progress_cards_enabled: false\n', encoding='utf-8')
    clock[0] += live_switches.LIVE_CONFIG_MAX_STALENESS_SECONDS
    assert client.poll_progress(replace(pending, request_id='attempt2')).render_kind == 'text'
    assert client.poll_progress(old).render_kind == 'card'


# LLM: 投递线程的兜底：单轮意外异常（例如持续落盘失败时 release_claim 抛错）不能让 `_run` 静默退出——
#   线程一死之后所有通道回复都停了且没有信号。这里用真实 `_run` 循环，让 run_once 第一次抛、
#   第二次照常投递，断言线程活着、异常被记下、后续投递仍然发生。
# 函数用途: 断言投递循环在单轮异常后继续工作。
def test_delivery_loop_survives_one_unexpected_error_and_keeps_delivering() -> None:
    from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryWorker

    delivered: list[str] = []
    calls = {"n": 0}

    def deliver(_record, text):
        delivered.append(text)
        return True

    worker = GatewayReplyDeliveryWorker(
        GatewayReplyDeliveryStore(None),
        poll_response=MagicMock(return_value="final reply"),
        deliver_response=deliver,
    )

    # 用真实 _run 循环：包一层 run_once，第一次抛意外异常，之后走真实实现。
    real_run_once = worker.run_once

    def flaky_run_once():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full while releasing claim")
        return real_run_once()

    worker.run_once = flaky_run_once
    worker._poll_interval = 0.01
    thread = threading.Thread(target=worker._run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not delivered:
            time.sleep(0.01)
        assert thread.is_alive(), "投递线程不能在单轮异常后退出"
        assert calls["n"] >= 2, calls
    finally:
        worker._stop.set()
        worker._wake.set()
        thread.join(timeout=3)
    assert not thread.is_alive()


# LLM: 兜底只捕 Exception，停止信号必须原样上抛：项目约定 InterruptedError（OSError 子类）是真实停止信号，
#   被当成"单轮意外"吞掉会让上层的中断处置失效。BlockingIOError 是“锁正忙”的临时状态，见下一条用例。
#   第二次被调用说明异常确实被吞了：停住循环，让 pytest.raises 以"没有抛出"干净失败，避免挂死。
# 函数用途: 断言投递循环对停止信号直接放行、不再继续轮询。
@pytest.mark.parametrize("exc_type", [InterruptedError])
def test_delivery_loop_propagates_interrupt_signals(exc_type) -> None:
    worker = GatewayReplyDeliveryWorker(
        GatewayReplyDeliveryStore(None),
        poll_response=MagicMock(return_value=None),
        deliver_response=MagicMock(return_value=True),
        poll_interval=0.01,
    )
    calls = {"n": 0}

    def interrupted():
        calls["n"] += 1
        if calls["n"] > 1:
            worker._stop.set()
            return 0
        raise exc_type("interrupted while waiting")

    worker.run_once = interrupted
    with pytest.raises(exc_type):
        worker._run()



# LLM: BlockingIOError 在本项目表示“锁正忙”（json_io 非阻塞锁、目录锁），是临时状态：投递线程遇到它必须
#   记录后继续下一轮，不能退出——否则一次锁冲突就会永久停掉所有通道回复（3a 挑入 g2bfix4 时纠正）。
# 函数用途: 断言锁正忙时投递循环不退出、下一轮照常再试。
def test_delivery_loop_keeps_running_after_lock_busy() -> None:
    worker = GatewayReplyDeliveryWorker(
        GatewayReplyDeliveryStore(None),
        poll_response=MagicMock(return_value=None),
        deliver_response=MagicMock(return_value=True),
        poll_interval=0.01,
    )
    calls = {"n": 0}

    def busy_then_stop():
        calls["n"] += 1
        if calls["n"] == 1:
            raise BlockingIOError("共享文件线程锁繁忙")
        worker._stop.set()
        return 0

    worker.run_once = busy_then_stop
    worker._run()
    assert calls["n"] == 2

# LLM: BaseException 护栏：KeyboardInterrupt/SystemExit 不是"单轮意外"，必须穿过兜底，
#   否则"停止/退出"类信号会被吞掉、循环继续跑。第二次被调用说明被吞了：停住循环让断言失败。
# 函数用途: 断言投递循环不吞 KeyboardInterrupt 和 SystemExit。
@pytest.mark.parametrize("exc_type", [KeyboardInterrupt, SystemExit])
def test_delivery_loop_does_not_swallow_base_exceptions(exc_type) -> None:
    worker = GatewayReplyDeliveryWorker(
        GatewayReplyDeliveryStore(None),
        poll_response=MagicMock(return_value=None),
        deliver_response=MagicMock(return_value=True),
        poll_interval=0.01,
    )
    calls = {"n": 0}

    def fatal():
        calls["n"] += 1
        if calls["n"] > 1:
            worker._stop.set()
            return 0
        raise exc_type()

    worker.run_once = fatal
    with pytest.raises(exc_type):
        worker._run()


# LLM: 持续失败日志限频：同类异常在 60 秒窗口内只记一条并累计次数，窗口过后输出被抑制的汇总；
#   没有限频的话轮询约每秒一轮，持续异常会把日志刷爆（g2bfix4 ②）。
# 函数用途: 断言同一异常重复出现只记一次、窗口过后带被抑制计数再记。
def test_delivery_loop_error_logging_is_rate_limited(caplog) -> None:
    worker = GatewayReplyDeliveryWorker(
        GatewayReplyDeliveryStore(None),
        poll_response=MagicMock(return_value=None),
        deliver_response=MagicMock(return_value=True),
    )

    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            worker._log_loop_error(OSError("disk full while releasing claim"))
    first_batch = [r for r in caplog.records if "delivery loop error" in r.getMessage()]
    assert len(first_batch) == 1

    # 把上次记录时间拨回限频窗口之前，模拟 60 秒后同类异常再次出现：
    # 先输出一条被抑制次数，再记当前一条。
    worker._loop_error_log_at -= 61.0
    with caplog.at_level(logging.WARNING):
        worker._log_loop_error(OSError("disk full while releasing claim"))
    messages = [r.getMessage() for r in caplog.records if "delivery loop error" in r.getMessage()]
    assert len(messages) == 3
    assert "repeated 4 more times" in messages[-2]
