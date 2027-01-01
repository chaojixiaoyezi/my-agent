"""真实本机 HTTP 在活动会话中投递、排队和重放输入。"""
from contextlib import contextmanager
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core._tool_loop_service import build_tool_loop_prompt
from agent_py_agent.agent.agent_core.runtime import guidance
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_binding import (
    GatewayActiveTurnTransition,
    GatewayTaskBindingWriter,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists
from agent_py_agent.tests.test_gateway_c_http_wait import request
from agent_py_agent.tests.test_gateway_prepared_route_immutability import _fingerprint
from agent_py_agent.tests.test_runtime_guidance import _tool_loop_params


@contextmanager
def foreground(tmp_path, monkeypatch):
    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                    gateway_per_user_owner_scoping=False), tmp_path / "workspace")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        thread = agent.conversation_store.threads.get_or_create(
            {
                "canonical_user_id": "local-agent",
                "channel": "chat",
                "channel_conversation_id": "active-cid",
                "channel_user_id": "local-agent",
            }
        )
        payload = {
            "id": "active-original",
            "request_id": "active-original",
            "kind": "ask",
            "goal": "处理原任务",
            "user_id": "local-agent",
            "conversation": {
                "enabled": True,
                "channel": "chat",
                "channel_conversation_id": "active-cid",
                "channel_user_id": "local-agent",
                "canonical_user_id": "local-agent",
            },
            "metadata": {
                "channel": "chat",
                "user_id": "local-agent",
                "client_input_digest": "active-original-digest",
            },
        }
        _fingerprint(payload)
        with inputs.gateway_input_transition(paths, payload["id"]):
            receipt, _ = inputs.load_or_prepare_gateway_input_locked(
                paths,
                request_id=payload["id"],
                client_input_digest="active-original-digest",
                client_message_id="",
                guidance_dedupe_key="",
                prepared_request=payload,
            )
            inputs.queue_gateway_input_locked(paths, receipt)
        path = paths.inbox / (payload["id"] + ".json")
        claim = claim_request(paths, path)
        assert claim
        lane = agent.conversation_store.claims.acquire(
            {
                "thread_id": thread.thread_id,
                "task_id": "gateway:" + claim.request_id,
                "reason": "gateway_foreground_turn",
            }
        )
        assert lane
        GatewayTaskBindingWriter(
            claim.path, claim.request_id, execution_attempt_id=claim.execution_attempt_id
        ).bind_conversation_claim(thread.thread_id)
        yield agent, agent.backend, paths, server, claim, thread, lane
    finally:
        server.stop()


def send(server, *, message="active-new-message", **options):
    body = {
        "goal": "补充：保留全部证据再说明结果",
        "conversation_id": "active-cid",
        "metadata": {"message_id": message},
        **options,
    }
    return request(
        server, "POST", "/ask", body, headers={"X-User-Id": "local-agent", "X-Channel": "chat"}
    )


def params_for(agent, claim, thread):
    return _tool_loop_params(
        request_id=claim.request_id,
        attempt_id=claim.execution_attempt_id,
        task_id="",
        task_attributes={"conversation_thread_id": thread.thread_id},
        active_turn_transition_callback=GatewayActiveTurnTransition(
            claim.path, claim.request_id, claim.execution_attempt_id
        ),
    )


def test_probe_then_original_safe_point_appends_and_original_provider_ack_consumes_once(
    tmp_path, monkeypatch
):
    with foreground(tmp_path, monkeypatch) as (agent, _backend, paths, server, claim, thread, _lane):
        code, status = send(server)
        assert code == 202
        params = params_for(agent, claim, thread)
        path = inputs.gateway_input_receipt_path(paths, status["request_id"])
        before = kept_bytes(path)
        assert guidance.has_pending_turn_input(agent, params)
        assert (
            kept_bytes(path) == before
            and len(agent.conversation_store.guidance.pending("request", claim.request_id)) == 1
        )
        assert guidance.inject_pending_turn_input(agent, params)
        receipt = inputs.read_gateway_input_receipt(paths, status["request_id"])
        assert receipt.state == "active_pending" and receipt.target_turn_id == claim.request_id
        assert len(params.active_turn_user_inputs) == 1
        assert not guidance.has_pending_turn_input(agent, params)
        assert not guidance.inject_pending_turn_input(agent, params)
        assert len(params.active_turn_user_inputs) == 1
        assert (
            guidance.mark_injected_turn_input_submitted(agent, params, provider_call_id="fake-call")
            == 1
        )
        response = EchoBackend().generate("仅测试已构造的补充输入")
        assert response.text
        assert guidance.acknowledge_injected_turn_input(agent, params) == 1
        assert (
            inputs.reconcile_gateway_input_request(
                paths,
                request_id=receipt.request_id,
                conversation_store=agent.conversation_store,
            )
            == "consumed"
        )
        assert len(agent.conversation_store.messages.recent(thread.thread_id)) >= 1
        assert not guidance.has_pending_turn_input(agent, params)


@pytest.mark.parametrize(
    "options",
    [
        {"input_media": [{"kind": "image", "ref": "synthetic-ref"}], "prompt_files": ["a.txt"]},
        {"prompt_files": ["a.txt"]},
        {"inject": ["保持格式"]},
        {"save": False},
        {"include_prompt": True},
        {"workspace": {"root": "somewhere"}},
    ],
)
def test_non_text_or_inequivalent_options_keep_complete_original_queue(
    tmp_path, monkeypatch, options
):
    with foreground(tmp_path, monkeypatch) as (_agent, _backend, paths, server, _claim, _thread, _lane):
        code, status = send(server, **options)
        if "workspace" in options and "cwd" not in options["workspace"]:
            assert code == 400 and status["error_code"] == "GATEWAY_WORKSPACE_INVALID", status
            assert status["effect_outcome"] == "not_started" and status["request_id"]
            assert inputs.read_gateway_input_receipt(paths, status["request_id"]) is None
            assert not kept_exists(paths.inbox / (status["request_id"] + ".json"))
            return
        assert code == 202 and status["input_state"] == "queued", status
        receipt = inputs.read_gateway_input_receipt(paths, status["request_id"])
        assert (
            read_json_file(paths.inbox / (receipt.request_id + ".json"))
            == receipt.prepared_request
        )
        for key, value in options.items():
            assert receipt.prepared_request[key] == value


def test_presentation_only_turn_does_not_drain_or_claim_new_input(tmp_path, monkeypatch):
    with foreground(tmp_path, monkeypatch) as (agent, _, paths, server, claim, thread, _lane):
        code, status = send(server)
        assert code == 202 and status["input_state"] == "active_pending"
        path = inputs.gateway_input_receipt_path(paths, status["request_id"])
        before = kept_bytes(path)
        params = params_for(agent, claim, thread)
        presentation = replace(params, consume_pending_turn_input=False, active_turn_user_inputs=[])
        build_tool_loop_prompt(agent, presentation)
        assert not presentation.active_turn_user_inputs
        assert kept_bytes(path) == before
        assert len(agent.conversation_store.guidance.pending("request", claim.request_id)) == 1
        build_tool_loop_prompt(agent, params)
        assert len(params.active_turn_user_inputs) == 1


@pytest.mark.parametrize("status", ["finished", "failed", "cancelled"])
def test_original_canonical_finished_lane_proves_idle_and_keeps_queue_options(tmp_path, monkeypatch, status):
    with foreground(tmp_path, monkeypatch) as (agent, _, paths, server, claim, thread, lane):
        completed = agent.conversation_store.claims.finish(
            {"thread_id": thread.thread_id, "claim_id": lane["claim_id"], "status": status}
        )
        assert completed["status"] == status
        code, reply = send(server)
        assert code == 202 and reply["input_state"] == "queued", reply
        receipt = inputs.read_gateway_input_receipt(paths, reply["request_id"])
        assert read_json_file(paths.inbox / (receipt.request_id + ".json")) == receipt.prepared_request
        assert not agent.conversation_store.guidance.pending("request", claim.request_id)


def test_explicit_defaults_and_replayed_input_keep_exact_original_guidance(tmp_path, monkeypatch):
    with foreground(tmp_path, monkeypatch) as (agent, _backend, paths, server, claim, _thread, _lane):
        text = "  请保留结构化证据。\n "
        options = dict(goal=text, save=True, include_prompt=False, inject=[], prompt_files=[], input_media=[])
        code, accepted = send(server, **options)
        assert code == 202 and accepted["input_state"] == "active_pending", accepted
        rid = accepted["request_id"]
        receipt = inputs.read_gateway_input_receipt(paths, rid)
        assert receipt.target_turn_id == claim.request_id and receipt.prepared_request["goal"] == text
        path = inputs.gateway_input_receipt_path(paths, rid)
        before = kept_bytes(path)
        code, replay = send(server, **options)
        assert code == 202 and replay["request_id"] == rid
        assert kept_bytes(path) == before and not kept_exists(paths.inbox / (rid + ".json"))
        entry, = agent.conversation_store.guidance.pending("request", claim.request_id)
        assert entry.message == text.strip()


def test_interjection_client_capabilities_do_not_upgrade_original_turn(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.request_execution import (
        _gateway_client_supports_tool_approval,
    )

    with foreground(tmp_path, monkeypatch) as (agent, _backend, paths, server, claim, _thread, _lane):
        before = read_json_file(claim.path)
        assert not _gateway_client_supports_tool_approval(before)
        code, status = send(server, client_capabilities={"tool_approval": True})
        assert code == 202 and status["input_state"] == "active_pending", status
        receipt = inputs.read_gateway_input_receipt(paths, status["request_id"])
        assert receipt.target_turn_id == claim.request_id
        assert _gateway_client_supports_tool_approval(receipt.prepared_request)
        assert not _gateway_client_supports_tool_approval(read_json_file(claim.path))
        assert len(agent.conversation_store.guidance.pending("request", claim.request_id)) == 1


# 引用身份对不上的消息不能插进正在做的事，留在完整的新提问里，由那里给出明确拒绝。
def test_quote_that_does_not_belong_to_this_message_is_not_put_into_the_active_turn(
    tmp_path, monkeypatch
):
    with foreground(tmp_path, monkeypatch) as (_agent, _backend, paths, server, _claim, _thread, _lane):
        quoted = {
            "schema": "quoted_message_references.v1",
            "channel": "feishu",
            "chat_id": "synthetic-chat",
            "current_message_id": "synthetic-message",
            "references": [{"ref": "synthetic-ref", "message_id": "om_synthetic"}],
        }
        code, status = send(
            server,
            metadata={"message_id": "native-quote-input", "quoted_message_references": quoted},
        )
        assert code == 202 and status["input_state"] == "queued", status
        receipt = inputs.read_gateway_input_receipt(paths, status["request_id"])
        assert receipt.prepared_request["metadata"]["quoted_message_references"] == quoted
        assert (
            read_json_file(paths.inbox / (receipt.request_id + ".json"))
            == receipt.prepared_request
        )
