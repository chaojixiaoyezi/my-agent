"""双 owner 走真实 Gateway 和模型适配器；每条线路独占回环 HTTP 服务。"""
from __future__ import annotations

import json
import re
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume
from agent_py_agent.agent.backends import gateway_helpers
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_context, request_execution
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.tests.test_b3_rework_provider_capability import _Provider, _response, _serve
from agent_py_agent.tests.test_model_profiles import add


class _Route(_Provider):
    def __init__(self, status):
        super().__init__()
        self.status = status
        self.calls = []

    def reply(self, path, payload):
        self.calls.append(payload["model"])
        if self.status != 200:
            return self.status, {"error": {"message": "synthetic-private-error", "code": "1016"}}
        if any(tool.get("function", {}).get("name") == "my_agent_capability_probe"
               for tool in payload.get("tools", ())):
            return super().reply(path, payload)
        self.business.append(payload)
        return 200, _response(False, "", {}, len(self.business))


@pytest.fixture(params=["chat", "feishu"])
def turn(tmp_path, request, monkeypatch):
    monkeypatch.setattr(gateway_helpers, "_request_retry_schedule", lambda _request: ())
    monkeypatch.setattr(provider_transient_auto_resume, "provider_transient_retry_delays", lambda _policy: ())
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    channel = request.param
    user = "ou_test" if channel == "feishu" else "local-agent"
    identity = ({"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user", "my_agent_owner_id": user}
                if channel == "feishu" else {})
    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                    enable_tools=False, stream_enabled=False, **identity), tmp_path)
    paths = gateway_paths(agent)
    for folder in (paths.inbox, paths.processing, paths.done, paths.failed, paths.responses):
        folder.mkdir(parents=True, exist_ok=True)
    row = {"id": "supply-request", "kind": "ask", "prompt": "请确认当前进度。", "user_id": user,
           "status": "processing", "turn_phase": "open", "execution_attempt_id": "attempt-one",
           "metadata": {"channel": channel, "channel_chat_type": "p2p", "user_id": user},
           "conversation": {"canonical_user_id": user, "channel": channel,
                            "channel_conversation_id": "session", "channel_user_id": user}}
    path = paths.processing / f"{row['id']}.json"
    path.write_text(json.dumps(row), encoding="utf-8")
    context = request_context.GatewayAskRunContext(agent, row, path, paths.responses / "response.json", row["id"], None)
    thread = request_context.preflight_gateway_conversation(request_context.GatewayConversationLoadRequest(
        agent, row, row["id"], row["prompt"])).thread_id
    with ExitStack() as stack:
        def route(name, status=200, **kwargs):
            server = _Route(status)
            endpoint = stack.enter_context(_serve(server))
            key, _ = add(agent, model_name=name, api_base=endpoint, model_backend="openai_compatible",
                         model_context_window_tokens=250_000, **kwargs)
            return key, server

        original, primary = route("春风", 530)
        execute_model_profile_operation(agent, "select", {"profile_id": original}, thread_id=thread)
        yield SimpleNamespace(agent=agent, channel=channel, route=route, primary=primary, original=original,
                              context=context, thread_id=thread)
    agent.tools.close_mcp_clients()


def _ask(turn):
    before = turn.agent.conversation_store.threads.require(turn.thread_id)
    result = request_execution._run_gateway_ask(turn.context)
    after = turn.agent.conversation_store.threads.require(turn.thread_id)
    assert after.model_profile_id == before.model_profile_id == turn.original
    assert after.model_selection_revision == before.model_selection_revision
    assert result.channel_delivery["content"] == result.response
    assert all(value not in result.response for value in (
        turn.original, "http", "127.0.0.1", "synthetic-private-error", "Traceback", "ProviderTransientError"))
    return result.response


def test_one_reply_uses_owner_default_before_profile_order(turn):
    _, other = turn.route("清晨")
    key, backup = turn.route("秋月")
    execute_model_profile_operation(turn.agent, "set_default", {"profile_id": key})
    assert _ask(turn) == "这个会话原来用的模型（春风）现在连不上，这次先用 秋月 回答你。\n检查完成。"
    assert turn.primary.calls == ["春风"] and backup.calls == ["秋月"] and not other.calls


def test_all_dead_show_one_plain_sentence(turn):
    _, backup = turn.route("秋月", 530)
    reply = _ask(turn)
    assert "春风" in reply and "连不上" in reply and "自动重试" in reply
    assert re.search(r"\d\d-\d\d \d\d:\d\d", reply)
    assert reply.count("。") == 1 and "这条消息还没处理" in reply
    assert "Esc" not in reply and "停止" not in reply
    assert turn.primary.calls == ["春风"] and backup.calls == ["秋月"]


def test_healthy_route_never_calls_alternate(turn):
    _, backup = turn.route("秋月")
    turn.primary.status = 200
    assert _ask(turn) == "检查完成。"
    assert turn.primary.calls == ["春风"] and not backup.calls


def test_probe_outage_uses_first_enabled_chat_profile(turn):
    turn.agent.config.enable_tools = True
    _, disabled = turn.route("未启用", enabled=False)
    _, first = turn.route("秋月")
    _, last = turn.route("夜色")
    assert _ask(turn).startswith("这个会话原来用的模型（春风）现在连不上，这次先用 秋月 回答你。")
    assert turn.primary.calls and not disabled.calls and not last.calls
    assert first.business and first.probes


def test_background_outage_cools_until_fresh_foreground_retries_once(turn):
    import time

    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
        FakeDeliveryService,
    )

    _, backup = turn.route("秋月")
    store = turn.agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=turn.agent, store=store, channels=FakeDeliveryService())
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    now = time.time()
    store.tasks.bind({"thread_id": turn.thread_id, "task_id": "test-task", "goal": "检查合成条目",
                      "work_name": "简报", "now": now})
    store.wakes.raise_signal({"thread_id": turn.thread_id, "root_task_id": "test-task",
                              "reason": "subagent_runner_finished", "now": now})
    assert scheduler.tick(now=now + 1) == []
    assert turn.primary.calls and not backup.calls
    before = list(turn.primary.calls)
    # 后台仍在退避；新输入解除瞬断抑制，先试原线路一次，不能直接跳到备用线路。
    assert not scheduler._supply_backoff.should_attempt(turn.thread_id, now + 2)
    assert turn.primary.calls == before and not backup.calls
    assert _ask(turn).startswith("这个会话原来用的模型（春风）现在连不上，这次先用 秋月 回答你。")
    assert turn.primary.calls == before + ["春风"] and backup.calls == ["秋月"]
    assert scheduler._supply_backoff.should_attempt(turn.thread_id, now + 3)


def test_permanent_error_never_changes_route(turn):
    from agent_py_agent.agent.backends.errors import ProviderRequestRejectedError

    turn.primary.status = 403
    _, backup = turn.route("秋月")
    with pytest.raises(ProviderRequestRejectedError):
        _ask(turn)
    assert not backup.calls


def test_no_profile_does_not_display_unsafe_model_name(turn):
    key, _ = turn.route("https://fake.invalid/private", 530)
    execute_model_profile_operation(turn.agent, "select", {"profile_id": key}, thread_id=turn.thread_id)
    turn.original = key
    reply = _ask(turn)
    assert "fake.invalid" not in reply and "自动重试" in reply


def test_only_route_down_closes_gateway_with_host_answer(turn):
    response = request_execution._handle_gateway_request(turn.agent, turn.context.request_path)
    assert response.get("status") == "done", response.get("error_code")
    assert "春风" in response["response"] and "自动重试" in response["response"]
    assert "备用模型" not in response["response"] and "synthetic-private-error" not in response["response"]
    assert response["runtime_source"] == "foreground_supply"
    assert not response.get("provider_transient_resume")
    assert turn.primary.calls == ["春风"]


def test_sampling_fallback_skips_disabled_and_delivers_one_public_reply(turn):
    disabled, unused = turn.route("未启用", enabled=False)
    chosen, active = turn.route("月光")
    result = request_execution._run_gateway_ask(turn.context)
    assert result.response == result.channel_delivery["content"] == (
        "这个会话原来用的模型（春风）现在连不上，这次先用 月光 回答你。\n检查完成。")
    assert chosen not in result.response and disabled not in result.response
    assert not unused.calls and active.calls == ["月光"]


def test_real_gateway_retry_scope_does_not_requeue_or_change_profile(turn):
    _, backup = turn.route("秋月")
    response = request_execution._handle_gateway_request(turn.agent, turn.context.request_path)
    assert response.get("status") == "done", response.get("error_code")
    assert response["response"].startswith("这个会话原来用的模型（春风）现在连不上，这次先用 秋月 回答你。")
    assert not response.get("provider_transient_resume")
    assert backup.calls == ["秋月"]
    assert turn.agent.conversation_store.threads.require(turn.thread_id).model_profile_id == turn.original


@pytest.mark.parametrize("seen", ["stream", "tool"])
def test_no_switch_after_effect_or_visible_output(turn, seen, monkeypatch):
    from agent_py_agent.agent.agent_core import _tool_loop_service
    from agent_py_agent.agent.backends.errors import ProviderTransientError

    _, backup = turn.route("秋月")
    original = _tool_loop_service._request_tool_loop_model_response

    def record(agent, model_params, tool_rounds, **kwargs):
        if seen == "stream":
            model_params.live_archive_state["_model_output_displayed"] = True
        else:
            model_params.executed_tools.append("read_file")
        return original(agent, model_params, tool_rounds, **kwargs)

    monkeypatch.setattr(_tool_loop_service, "_request_tool_loop_model_response", record)
    with pytest.raises(ProviderTransientError):
        _ask(turn)
    assert turn.primary.calls and not backup.calls


def test_dead_owner_default_is_not_tried_twice_at_gateway(turn):
    execute_model_profile_operation(turn.agent, "set_default", {"profile_id": turn.original})
    _, backup = turn.route("明月")
    response = request_execution._handle_gateway_request(turn.agent, turn.context.request_path)
    assert response["status"] == "done"
    assert response["response"] == "这个会话原来用的模型（春风）现在连不上，这次先用 明月 回答你。\n检查完成。"
    assert turn.primary.calls == ["春风"] and backup.calls == ["明月"]
    assert turn.agent.conversation_store.threads.require(turn.thread_id).model_profile_id == turn.original
