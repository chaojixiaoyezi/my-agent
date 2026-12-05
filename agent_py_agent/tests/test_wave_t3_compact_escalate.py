"""同一 Gateway 请求的预检恢复按本片工具进展升级。"""
import json
import threading
from copy import deepcopy
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.delivery import PendingGatewayReply
from agent_py_agent.agent.adapter.manager import ChannelManager
from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.compact_request_recovery import PreparedCompactRecovery
from agent_py_agent.agent.agent_core.models import AgentRunResult
from agent_py_agent.agent.agent_core.native_tool_protocol import select_tool_protocol
from agent_py_agent.agent.agent_core.runtime.loop_support import _native_ir_with_applied_summary
from agent_py_agent.agent.agent_core.tool_ir_history import _native_provider_history_messages
from agent_py_agent.agent.backends.tool_ir import AssistantTurn
from agent_py_agent.agent.conversation.active_turn_compact import (
    model_visible_active_turn_tool_calls,
)
from agent_py_agent.agent.conversation.bot_tool_policy import bot_execution_constraints
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_tool_identity import compact_tool_ref_key
from agent_py_agent.agent.conversation.im_task_status import im_task_status_facts
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_model_observation import GatewayModelObservation
from agent_py_agent.agent.gateway_parts import request_context, request_execution
from agent_py_agent.agent.gateway_parts.client_credentials import gateway_client_credentials
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.http_handlers import _public_result
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.recovery import terminalize_gateway_request_file
from agent_py_agent.agent.gateway_parts.request_errors import gateway_provider_error_projection
from agent_py_agent.agent.model_request_selection import _HOST
from agent_py_agent.agent.prompting_parts.builder import PromptBuildRequest, ToolSections
from agent_py_agent.agent.settings import AgentConfig, model_profiles
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_history_call,
    canonical_history_result,
)
from agent_py_agent.tests.test_adapter_manager import DummyAdapter
from agent_py_agent.tests.test_model_profiles import add


@pytest.fixture
def summary_provider():
    payloads = []
    summary = (
        "[compact-live-handoff.v2]\n"
        "user_requirements: 核对原始资料。\n"
        "key_files: 原始资料归档。\n"
        "verified_results: 已读取资料。\n"
        "errors_and_side_effects: 未执行写操作。\n"
        "pending_user_requests: 继续核对。\n"
        "current_work: 检查已归档结果。\n"
        "next_step: 从已确认记录继续。"
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format, *args):
            return

        def do_POST(self):
            payloads.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({
                "content": [{"type": "text", "text": summary}],
                "stop_reason": "end_turn", "usage": {"input_tokens": 101, "output_tokens": 12},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", payloads
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _bot_receipt(agent, context, thread_id, identity):
    store = agent.conversation_store
    fields = {"bot_mode": "action_avatar", "bot_generation": 1, "learning_excluded": False}
    store.threads.update_atomic(thread_id, lambda row: replace(row, metadata=row.metadata | fields))
    home = resolve_owner_home(agent.home_paths.root, identity)
    policy = {
        **fields, "schema": "plugin_execution_policy.v1", "thread_id": thread_id,
        "network": False, "tool_names": [], "read_only_mode": False,
        "budgets": {"max_tool_calls": 20},
        "bot_execution_policy": bot_execution_constraints(home, 20, False),
    }
    context.request["source"] = "plugin"
    context.request["metadata"].update(fields, plugin_execution_policy=policy)
    prepared = deepcopy(context.request)
    prepared["conversation"] = {"thread_id": thread_id}
    receipt = gateway_paths(agent).root / "input_receipts" / f"{context.request_id}.json"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    write_json_file(receipt, {
        "schema_version": "gateway_input_receipt.v3",
        "request_id": context.request_id,
        "prepared_request": prepared,
    })


def _gateway(tmp_path, channel, with_bot, endpoint):
    actor = "ou_wave_t3" if channel == "feishu" else "main"
    identity = OwnerIdentity.provider_user(channel, actor) if channel == "feishu" else OwnerIdentity.local_main()
    root = tmp_path / "home"
    home = resolve_owner_home(root, identity)
    config = AgentConfig(
        model_backend="echo", my_agent_home=str(root), enable_tools=False, enable_plugins=False,
        memory_compact_remote_enabled=False, stream_enabled=False, gateway_event_hub_ring_events=0,
        my_agent_owner_provider=identity.provider, my_agent_owner_kind=identity.owner_kind,
        my_agent_owner_id=identity.owner_id,
    )
    agent = SimpleAgent(config, home.home_dir)
    assert agent.home_paths.owner_home_dir == home.home_dir
    paths = gateway_paths(agent)
    for path in (paths.processing, paths.responses):
        path.mkdir(parents=True, exist_ok=True)
    request = {
        "id": "wave-t3-request", "kind": "ask", "prompt": "核对原有工具记录并继续",
        "status": "processing", "turn_phase": "open", "execution_attempt_id": "transport-one",
        "owner_id": home.owner_id, "host_request_owner.v1": asdict(identity), "user_id": actor,
        "metadata": {"channel": channel, "user_id": actor, "channel_chat_type": "p2p", "channel_chat_id": "oc_wave_t3"},
        "conversation": {
            "canonical_user_id": actor, "channel": channel, "channel_conversation_id": "oc_wave_t3",
            "channel_user_id": actor,
        },
    }
    request_path = paths.processing / f"{request['id']}.json"
    context = request_context.GatewayAskRunContext(
        agent, request, request_path, paths.responses / "response.json", request["id"], None,
    )
    thread_id = request_context.preflight_gateway_conversation(request_context.GatewayConversationLoadRequest(
        agent, request, context.request_id, request["prompt"],
    )).thread_id
    profile, _ = add(agent, model_name="original-model", model_context_window_tokens=250_000, api_base=endpoint)
    model_profiles.execute_model_profile_operation(agent, "select", {"profile_id": profile}, thread_id=thread_id)
    if with_bot:
        _bot_receipt(agent, context, thread_id, identity)
    write_json_file(request_path, request)
    return SimpleNamespace(agent=agent, context=context, thread_id=thread_id)


def _deliver_feishu_failure(agent, context, response, expected_error):
    paths = gateway_paths(agent)
    terminalize_gateway_request_file(
        paths, context.request_path, paths.failed, context.request_id,
        conversation_store=agent.conversation_store, terminal_response=response,
    )
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    try:
        server.start()
        assert server.request_event_hub is None
        manager = ChannelManager(
            server.server.server_address[1], delivery_state_dir=agent.home_paths.owner_home_dir / "test_delivery",
        )
        manager._reply_poll_client.credentials = gateway_client_credentials(agent)
        receiver = DummyAdapter()
        receiver.adapter_name = "feishu"
        manager.register_adapter(receiver)
        pending = PendingGatewayReply(
            context.request_id, "feishu", context.request["user_id"], "om_wave_t3",
            conversation_id=context.request["conversation"]["channel_conversation_id"],
        )
        worker = manager._reply_delivery
        _, created = worker.enqueue(pending)
        assert created and worker.run_once() == 1
        assert worker.store.was_sent(pending.stable_id)
        _, duplicated = worker.enqueue(pending)
        assert not duplicated and worker.run_once() == 0
        from agent_py_agent.agent.adapter.protocol import provider_message_reference

        assert len(receiver._send_calls) == 1
        delivered_user, delivered_message = receiver._send_calls[0]
        assert delivered_user == pending.user_id
        assert delivered_message.content.startswith("错误：")
        assert expected_error in delivered_message.content
        assert provider_message_reference(context.request_id) in delivered_message.content
    finally:
        server.stop()

def _recover(observer, host, prompt, rows):
    agent = observer.context.agent
    recovery = observer.compact_recovery
    assert isinstance(recovery, PreparedCompactRecovery)
    loop = ToolLoopExecuteParams(
        user_prompt=prompt, memories=[], runtime_injections=host.inject, prompt_files=host.prompt_files,
        tool_catalog_section="", tool_recommendations_section="", tool_context=[], effective_on_chunk=host.on_chunk,
        allowed_tools=host.allowed_tools, write_boundary=host.write_boundary, task_attributes=host.task_attributes,
        request_id=host.request_id, run_id="run-wave-t3", task_id=host.task_id, one_shot_tool_calls=set(),
        executed_tools=[], archive_tool_calls=deepcopy(rows), context_scope=host.context_scope,
        conversation_history_seed=host.conversation_history_seed, compact_context=host.compact_context,
        tool_protocol_snapshot=select_tool_protocol(agent, run_id="run-wave-t3"),
    )
    visible = model_visible_active_turn_tool_calls(
        agent, host.task_attributes, loop.archive_tool_calls, compact_context=loop.compact_context,
    )
    for row in visible:
        call = canonical_history_call(
            row["tool"], {"path": f"{row['call_id']}.txt"}, call_id=row["call_id"], run_id=row["run_id"],
            attempt_id=row["attempt_id"], turn_id=row["turn_id"],
        )
        loop.tool_ir_history.extend((
            AssistantTurn(tool_calls=[call]),
            canonical_history_result(call, row["output_preview"] * 4, handler_executed=row["handler_executed"]),
        ))
    loop.tool_ir_history[:] = _native_ir_with_applied_summary(
        loop.tool_ir_history, compact_context=loop.compact_context, history_seed=loop.conversation_history_seed,
    )
    loop.provider_history_messages.extend(_native_provider_history_messages(loop, include_compact_summary=False))
    rendered = observer.render(agent, loop, PromptBuildRequest(
        prompt, [], inject=host.inject, tools=ToolSections(native_tool_use=True), context_scope=host.context_scope,
    ))
    assert rendered
    observer.prepare_request(agent, loop, rendered)


def _record(context, number, **changes):
    attempt = f"tool-attempt-{number}"
    context.request["runtime_authority"] = {
        "schema_version": "gateway_runtime_authority.v1", "request_id": context.request_id,
        "gateway_execution_attempt_id": context.request["execution_attempt_id"], "task_id": "task-wave-t3",
        "run_id": "run-wave-t3", "agent_run_id": "agent-wave-t3", "attempt_id": attempt,
    }
    return {
        "run_id": "run-wave-t3", "attempt_id": attempt, "turn_id": f"turn-{number}", "call_id": f"call-{number}",
        "tool": "read_file", "request_id": context.request_id, "conversation_request_id": context.request_id,
        "ok": True, "handler_executed": True, "effect_outcome": "none", "tool_operation_status": "succeeded",
        "output_preview": f"第 {number} 份原始资料的独立校验记录。" * 180,
    } | changes


@pytest.mark.parametrize(("channel", "with_bot"), [("chat", False), ("feishu", False), ("feishu", True)])
@pytest.mark.parametrize("scenario", ["covered", "progress", "unknown", "running", "degraded", "uncovered"])
def test_gateway_preflight_retry_uses_current_slice_progress(tmp_path, monkeypatch, channel, with_bot, scenario, summary_provider):
    endpoint, summaries = summary_provider
    fixture = _gateway(tmp_path, channel, with_bot, endpoint)
    agent, context = fixture.agent, fixture.context
    rows, recoveries = [], []
    original = agent.conversation_store.threads.require(fixture.thread_id)

    def run(prompt, *, params):
        observer = _HOST.get()
        assert isinstance(observer, GatewayModelObservation)
        assert isinstance(params, request_execution._BotGatewayRunParams) is with_bot
        assert params.carried_archive_tool_calls == rows
        recoveries.append(observer.compact_recovery)
        turn = len(recoveries)
        trigger = "preflight"
        if turn == 1:
            rows.append(_record(observer.context, turn))
            if scenario != "degraded":
                trigger = "provider_error"
        elif turn == 2 and scenario == "degraded":
            _recover(observer, params, prompt, rows)
            assert observer.compact_recovery.consumed and not observer.compact_recovery.committed
            # 在 run 边界交还已使用的临时恢复，验证宿主先收口再考虑强制恢复。
            observer.compact_recovery.degraded = True
        elif turn == 2:
            _recover(observer, params, prompt, rows)
            assert observer.compact_recovery.committed
        elif turn == 3:
            _recover(observer, params, prompt, rows)
            assert observer.compact_recovery.resolved_input is not None
            assert observer.compact_recovery.consumed and not observer.compact_recovery.committed
            if scenario in {"progress", "unknown", "running", "uncovered"}:
                changes = {
                    "progress": {}, "unknown": {"effect_outcome": "unknown"},
                    "running": {"tool_operation_status": "running"},
                    "uncovered": {"handler_executed": False},
                }[scenario]
                rows.append(_record(observer.context, turn, **changes))
        elif scenario == "covered":
            # 旧实现继续消耗可选空恢复，直到原有的无进展上限。
            _recover(observer, params, prompt, rows)
        elif turn == 4:
            if scenario == "uncovered":
                _recover(observer, params, prompt, rows)
                rows.append(_record(observer.context, turn))
            if scenario not in {"progress", "uncovered"}:
                return AgentRunResult(prompt, "核对完成", "fixture", 0, archive_tool_calls=deepcopy(rows))
        elif (turn == 12 and scenario == "uncovered") or (turn == 11 and scenario == "progress"):
            # 只有前次确认成功重置计数，才能再经过七个无进展切片。
            return AgentRunResult(prompt, "核对完成", "fixture", 0, archive_tool_calls=deepcopy(rows))
        assert turn < 12
        return AgentRunResult(
            prompt, "", "fixture", 0, runtime_status="context_overflow", runtime_source=trigger,
            archive_tool_calls=deepcopy(rows),
        )

    monkeypatch.setattr(agent, "run", run)
    terminal_code = {
        "covered": "COMPACT_SOURCE_EMPTY", "degraded": "COMPACT_LOCAL_RECOVERY_EXHAUSTED",
    }.get(scenario)
    if channel == "feishu":
        response = request_execution._handle_gateway_request(agent, context.request_path)
        public = _public_result(response)
        if terminal_code is None:
            assert response["ok"] is True, response
            assert public["response"] == "核对完成"
        else:
            assert response["status"] == public["status"] == "failed"
            assert response["error_code"] == public["error_code"] == terminal_code
            assert public["error"] and not public.get("response")
            _deliver_feishu_failure(agent, context, response, public["error"])
        thread = agent.conversation_store.threads.require(fixture.thread_id)
        spec = context.request["conversation"]
        scope = GatewayControlScope(
            spec["channel_user_id"], "feishu", spec["channel_conversation_id"],
            resolved_owner=OwnerIdentity.provider_user("feishu", spec["channel_user_id"]),
        )
        status = im_task_status_facts(agent, thread, scope)
        assert (status.get("queued"), status.get("running"), status.get("waiting_input")) == (0, 0, 0), status
    elif terminal_code is not None:
        with pytest.raises(ConversationCompactError) as caught:
            request_execution._run_gateway_ask(context)
        assert caught.value.code == terminal_code, str(caught.value)
        assert gateway_provider_error_projection(caught.value)["error_code"] == terminal_code
    else:
        assert request_execution._run_gateway_ask(context).response == "核对完成"

    thread = agent.conversation_store.threads.require(fixture.thread_id)
    if scenario == "degraded":
        assert len(recoveries) == 2
        assert recoveries[1].force is False
        assert thread.compact_generation == original.compact_generation
    else:
        assert [item.force for item in recoveries[1:4]] == [True, False, scenario != "progress"]
        assert recoveries[1].committed
        assert recoveries[1].committed_thread.compact_checkpoint_id
        assert recoveries[1].committed_thread.compact_source_tool_pairs == 1
        assert len(recoveries) == {"progress": 11, "uncovered": 12}.get(scenario, 4)
        assert thread.compact_generation == original.compact_generation + (2 if scenario == "uncovered" else 1)
        if scenario == "uncovered":
            assert recoveries[3].committed and recoveries[3].committed_thread.compact_checkpoint_id
            assert recoveries[4].force is False
        assert {compact_tool_ref_key(row) for row in rows} == {
            ("run-wave-t3", f"tool-attempt-{i}", f"turn-{i}", f"call-{i}")
            for i in {"covered": [1], "uncovered": [1, 3, 4]}.get(scenario, [1, 3])
        }
    assert thread.compact_consecutive_failures == original.compact_consecutive_failures
    assert all(payload["model"] == "original-model" and not payload.get("tools") for payload in summaries)
    assert len(summaries) == {"degraded": 0, "uncovered": 2}.get(scenario, 1)
