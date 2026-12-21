"""真实本机停止一条仍在处理的本户回合后，规范终态和历史应一致。"""

import json
import time
from functools import partial

import pytest

from agent_py_agent.agent import gateway_model_observation as observation
from agent_py_agent.agent.adapter.manager import ChannelManager, _GatewayReplyPollClient
from agent_py_agent.agent.adapter.protocol import IncomingMessage
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import (
    GatewayAskParams,
    _process_gateway_requests,
    gateway_paths,
    request_execution,
    submit_gateway_ask,
)
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.client_service import (
    read_gateway_client_history,
    read_gateway_client_history_from_store,
)
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPHandler,
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.response_renderer import (
    read_gateway_terminal_envelope_report,
)
from agent_py_agent.cli.chat_parts.control_runtime import (
    ChatControlExecution,
    ChatControlState,
    execute_chat_control,
)
from agent_py_agent.tests.test_review_084_history import _owned_agent

_SESSION = "review-714"
_ORIGINAL = "合成前台额度暂不可用。"


def _features(history):
    assert history.ok and not history.load_errors
    timings = [event["payload"]["display"]["status"] for event in history.display_events
               if event.get("payload", {}).get("source_kind") == "turn_timing"]
    return timings, history.turns


def _final(store, thread, target):
    page = store.messages.history_page_report(thread, limit=16)
    assert not page.errors
    rows = [row for row in page.rows if row.role == "assistant"]
    assert len(rows) == 1 and rows[0].metadata["gateway_request_id"] == target
    assert rows[0].metadata["assistant_part_id"] == "final"
    return rows[0]


@pytest.mark.parametrize("channel", ["chat", "feishu"], ids=["tui", "feishu"])
@pytest.mark.parametrize("stop_while_running", [True, False], ids=["live-stop", "after-terminal"])
def test_real_own_stop_agrees_with_durable_history(tmp_path, monkeypatch, channel, stop_while_running):
    case = tmp_path / "single-owner"
    agent, thread, user = _owned_agent(case, channel)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    chat_id = _SESSION if channel == "feishu" else ""
    scope = GatewayControlScope(user_id=user, channel=channel, conversation_id=_SESSION)
    target, inbox, _ = submit_gateway_ask(paths, params=GatewayAskParams(
        prompt="请确认当前进度。", chat_session_id=_SESSION, rich_transcript=True, save=False, agent=agent,
        channel=channel, channel_user_id=user, canonical_user_id=user,
        channel_chat_type="p2p" if chat_id else "", channel_chat_id=chat_id,
    ))
    terminal_path = paths.terminal / inbox.name
    posts, accepted, lease = [], [], []
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    original_post = GatewayHTTPHandler.do_POST

    def count_post(handler):
        if handler.server is server.server:
            posts.append(handler.path)
        return original_post(handler)

    def quota(_self, _agent):
        raise observation.ForegroundSupplyUnavailable(_ORIGINAL)

    monkeypatch.setattr(GatewayHTTPHandler, "do_POST", count_post)
    monkeypatch.setattr(observation.ForegroundSupply, "before_probe", quota)
    server.start()
    try:
        host, port = server.server.server_address[:2]
        assert host == "127.0.0.1" and port not in (0, 8420)
        agent.config.gateway_port = port
        execution = ChatControlExecution(agent, True, ChatControlState(True, 0, "", time.time(), _SESSION,
                                                                        request_id=target))
        endpoint = _GatewayReplyPollClient(port)
        endpoint.credentials = GatewayClientCredentials(agent.home_paths.root, server._local_client_credential)
        # 路由仍走产品 adapter，只把它绑定到当前私有回环；不配置外部飞书发送器。
        from types import SimpleNamespace

        adapter = SimpleNamespace(gateway_port=port, _reply_poll_client=endpoint)
        adapter._submit_gateway_payload = partial(ChannelManager._submit_gateway_payload, adapter)
        message = IncomingMessage(channel, user, "/stop", f"stop-history-fixture-{channel}",
                                  conversation_id=_SESSION,
                                  metadata={"feishu_chat_type": "p2p", "feishu_chat_id": chat_id} if chat_id else {})

        def submit_stop():
            if channel == "chat":
                return execute_chat_control(execution, parse_conversation_control("/stop"), message_id=message.message_id)
            return ChannelManager._submit_gateway_ask(adapter, message)

        original_observe = request_execution._project_observed_gateway_run_facts

        def submit_at_final_observation(response, writer):
            original_observe(response, writer)
            assert response["id"] == target and response["turn_end_reason"] == "unfinished"
            before = read_json_file(paths.processing / inbox.name)
            assert before["id"] == target and before["status"] == "processing"
            assert before.get("cancel_requested") is not True and not terminal_path.exists()
            stopped = submit_stop()
            assert stopped.delivery_status == "accepted" and stopped.operation_id, stopped
            after = read_json_file(paths.processing / inbox.name)
            keys = ("id", "execution_attempt_id", "lease_epoch", "lease_owner")
            assert all(before[key] == after[key] for key in keys) and after["cancel_requested"] is True
            lease.append(after["execution_attempt_id"])
            accepted.append(stopped.operation_id)

        if stop_while_running:
            monkeypatch.setattr(request_execution, "_project_observed_gateway_run_facts", submit_at_final_observation)
        assert _process_gateway_requests(agent, paths) == 1
        assert _process_gateway_requests(agent, paths) == 0
        immediate = read_gateway_client_history(agent, scope=scope, max_turns=10)
        if not stop_while_running:
            terminal_bytes = terminal_path.read_bytes()
            old_final = _final(agent.conversation_store, thread, target)
            submit_stop()
            assert terminal_path.read_bytes() == terminal_bytes
            assert _final(agent.conversation_store, thread, target) == old_final
            assert read_gateway_client_history(agent, scope=scope, max_turns=10) == immediate
        assert posts == ["/client/turn-stop"]
        assert bool(accepted) == stop_while_running and len(accepted) <= 1
    finally:
        server.stop()

    reopened = ConversationStore(agent.conversation_store.storage.root, initialize=False)
    reloaded = read_gateway_client_history_from_store(reopened, scope=scope, max_turns=10)
    before_row, after_row = (_final(store, thread, target) for store in (agent.conversation_store, reopened))
    assert before_row == after_row and before_row.content == _ORIGINAL
    expected = "interrupted" if stop_while_running else "unfinished"
    canonical = read_gateway_terminal_envelope_report(terminal_path, request_id=target)
    assert not canonical.load_error and not canonical.durability_pending
    assert canonical.payload["status_phase"] == canonical.payload["terminal_response"]["turn_end_reason"] == expected
    if stop_while_running:
        assert canonical.payload["status_message"] == "已停止"
        assert [before_row.metadata["gateway_execution_attempt_id"]] == lease == [canonical.payload["execution_attempt_id"]]
    summary = {
        "channel": channel, "stop_while_running": stop_while_running, "stop_posts": len(posts),
        "terminal": canonical.payload["status_phase"], "history": _features(immediate)[0],
        "reopened_history": _features(reloaded)[0], "assistant_count": 1,
        "stored_reason": after_row.metadata["turn_end_reason"], "original_content_kept": True,
    }
    print("STOP_HISTORY_731 " + json.dumps(summary, sort_keys=True))
    assert _features(immediate) == _features(reloaded)
    assert summary["history"] == [expected] and summary["stored_reason"] == expected, summary
