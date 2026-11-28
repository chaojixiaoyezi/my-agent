"""真实后台 core、会话租约和隔离 HTTP 中的连续插话；供应商仅使用合成响应。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.conversation import BackgroundMainAgentRuntime
from agent_py_agent.agent.conversation.background_claim import (
    BackgroundClaimDependencies,
    run_claimed,
)
from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    bind_claim_execution,
    publish_claim_runtime_authority,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    read_gateway_input_receipt,
    reconcile_gateway_input_receipts,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.gateway_parts.workspace_scope import (
    GATEWAY_WORKSPACE_RECEIPT_KEY,
    gateway_request_workspace_scope,
)
from agent_py_agent.agent.tooling.registry_workspace import freeze_workspace_ref
from agent_py_agent.cli.chat_client_context import ActiveTurnInputDelivery, GatewayChatClientAgent
from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware
from agent_py_agent.tests.test_steer_delivery_recovery import _free_port, _gateway_agent


def test_two_tui_inputs_reach_running_background_before_any_compaction(tmp_path, monkeypatch):
    agent, paths = _gateway_agent(tmp_path)
    store = agent.conversation_store
    workspace = agent.root.resolve()
    assert workspace == (tmp_path / "ws").resolve()
    conversation = {"canonical_user_id": "local-agent", "channel_user_id": "local-agent",
                    "channel": "chat", "channel_conversation_id": "sess-steer"}
    thread = store.threads.get_or_create({
        **conversation, "cwd": str(workspace), "workspace_root": str(workspace),
        "runtime_workspace_roots": [str(workspace)],
    })
    assert thread.cwd == str(workspace) and thread.runtime_workspace_roots == (str(workspace),)
    link = store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-a", "goal": "合成任务"})
    waiting = paths.processing / "request-b.json"
    write_json_file_atomic(waiting, {
        "id": "request-b", "kind": "ask", "status": "processing", "turn_phase": "open",
        "conversation": conversation, "user_id": "local-agent",
    })
    GatewayTaskBindingWriter(waiting, "request-b").bind_conversation_claim(thread.thread_id)
    port = _free_port()
    client = GatewayChatClientAgent(SimpleNamespace(), SimpleNamespace(gateway_port=port), workspace,
                                    [workspace], agent.home_paths)
    assert client.gateway_request_workspace() == {"cwd": str(workspace), "roots": [str(workspace)]}
    other_workspace = (tmp_path / "other-ws").resolve()
    other_workspace.mkdir()
    other_client = GatewayChatClientAgent(SimpleNamespace(), SimpleNamespace(gateway_port=port), other_workspace,
                                          [other_workspace], agent.home_paths)
    wrong_workspace = other_client.gateway_request_workspace()
    assert gateway_request_workspace_scope(agent, {"workspace": wrong_workspace}) == (
        str(other_workspace), (str(other_workspace),),
    )
    ingress, wires, targets, deferred = [], [], [], []
    wrong_input_active = False
    wrong_guidance_writes = []
    guidance_type = type(store.guidance)
    append_once = guidance_type.append_once

    def observe_guidance(self, *args, **kwargs):
        if wrong_input_active:
            wrong_guidance_writes.append(True)
        return append_once(self, *args, **kwargs)

    monkeypatch.setattr(guidance_type, "append_once", observe_guidance)

    # LLM: 仅替换供应商生成；消息经过真 HTTP、原输入账本、后台 core 和提交确认，不改被测运行结果。
    # 函数用途: 在第一次模型调用中模拟两条 TUI 插话，让生产循环自己在下一安全点认领。
    def generate(_self, prompt, *args, **kwargs):
        nonlocal wrong_input_active
        wires.append(json.dumps(kwargs.get("messages") or prompt, ensure_ascii=False))
        if len(wires) == 1:
            target = client.request_background_notices("sess-steer", after=0)["execution_target"]
            targets.append(target)
            wrong_input_active = True
            try:
                deferred.append(other_client.post_gateway_json("/ask", {
                    "goal": "不同工作区的补充",
                    "user_id": "local-agent",
                    "channel": "chat",
                    "conversation_id": "sess-steer",
                    "workspace": wrong_workspace,
                    "metadata": {
                        "message_id": "wrong-workspace-input",
                        "expected_turn_id": target["turn_id"],
                        "expected_execution": target,
                    },
                }, timeout=5.0))
            finally:
                wrong_input_active = False
            for key, message in (("z-first", "补充甲"), ("a-second", "补充乙")):
                ingress.append(client.request_active_turn_input(
                    "sess-steer", message=message, message_id=key,
                    expected_turn_id=target["turn_id"], expected_execution=target,
                ))
            return ModelResponse(text="第一轮", backend="echo")
        return ModelResponse(text="已接收两条补充。", backend="echo")

    monkeypatch.setattr(EchoBackend, "generate", generate)
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store)
    dependencies = BackgroundClaimDependencies(
        claims=store.claims, claim_scope_id=lambda tid, _task: tid, child_owns_task=lambda _task: False,
        terminal_task=lambda _args: False, recovery_block=lambda _task: None, source_admission=lambda _wake: "",
        retire_source=lambda _args: None, run_once=runtime.run_once, runtime_facts=lambda: {},
        record_policy_failure=lambda _args: None, lease_seconds=60, heartbeat_interval_seconds=10,
    )
    server = GatewayHTTPServer(port, paths, params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=_build_gateway_auth_middleware(agent.config),
    ))
    server.start()
    try:
        result = run_claimed(dependencies, {
            "thread_id": thread.thread_id, "task_id": link.task_id, "reason": "scheduled_progress_report",
        })
        # HTTP 服务不包含主循环；推进同一个生产回执对账 tick，不直接改回执。
        reconcile_gateway_input_receipts(paths, agent)
        statuses = [client.request_active_turn_input_status(item.request_id) for item in ingress]
    finally:
        server.stop()
    (status, queued), = deferred
    assert status == 202 and queued["disposition"] == "queued", queued
    assert wrong_guidance_writes == []
    deferred_id = queued["request_id"]
    receipt = read_gateway_input_receipt(paths, deferred_id)
    assert receipt is not None and receipt.state == "queued" and not receipt.target_turn_id
    assert store.guidance.receipt(receipt.guidance_dedupe_key) is None
    queued_input = json.loads((paths.inbox / f"{deferred_id}.json").read_text(encoding="utf-8"))
    assert queued_input["goal"] == "不同工作区的补充"
    assert queued_input["workspace"] == wrong_workspace
    workspace_receipt = queued_input[GATEWAY_WORKSPACE_RECEIPT_KEY]
    assert workspace_receipt["workspace_path"] == str(other_workspace)
    assert workspace_receipt["workspace_roots"] == [str(other_workspace)]
    assert all("不同工作区的补充" not in wire for wire in wires)
    assert store.threads.load(thread.thread_id).cwd == str(workspace)
    assert result is not None and targets[0]["kind"] == "task" and targets[0]["task_id"] == link.task_id
    assert targets[0]["runtime_authority"]["attempt_id"]
    assert len(wires) == 2 and all(word not in wires[0] for word in ("补充甲", "补充乙"))
    assert wires[1].index("补充甲") < wires[1].index("补充乙")
    assert all(item.delivery is ActiveTurnInputDelivery.ACCEPTED for item in statuses), [
        (status.delivery, read_gateway_input_receipt(paths, item.request_id).state,
         read_gateway_input_receipt(paths, item.request_id).reconcile_error)
        for item, status in zip(ingress, statuses, strict=True)
    ]
    assert all(read_gateway_input_receipt(paths, item.request_id).state == "consumed" for item in ingress)
    assert all(not (paths.inbox / f"{item.request_id}.json").exists() for item in ingress)
    assert store.guidance.pending("request", "request-b") == []
    assert store.threads.load(thread.thread_id).compact_generation == 0



def test_compact_republish_retains_original_claim_workspace_inode(tmp_path):
    agent, _paths = _gateway_agent(tmp_path)
    store = agent.conversation_store
    workspace = agent.root.resolve()
    thread = store.threads.get_or_create({
        "canonical_user_id": "local-agent", "channel_user_id": "local-agent",
        "channel": "chat", "channel_conversation_id": "sess-compact-workspace",
        "cwd": str(workspace), "workspace_root": str(workspace),
        "runtime_workspace_roots": [str(workspace)],
    })
    task = store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-compact", "goal": "合成任务"})
    claim = store.claims.acquire({
        "thread_id": thread.thread_id, "task_id": task.task_id, "lease_seconds": 60,
        "reason": "scheduled_progress_report",
    })
    assert claim is not None
    scope_id = claim["claim_scope_id"]
    claim_path = store.claims.storage.background_claim_path(scope_id)
    claim_binding = ClaimExecutionBinding(store.claims, thread.thread_id, claim["claim_id"], scope_id)
    authority = {
        "invocation_run_id": "invoke-compact", "task_id": task.task_id, "run_id": "run-compact",
        "agent_run_id": "agent-compact", "attempt_id": "attempt-1",
    }
    frozen = freeze_workspace_ref(workspace)
    assert frozen is not None
    with bind_claim_execution(claim_binding):
        publish_claim_runtime_authority(authority, workspace_ref=frozen)
        publish_claim_runtime_authority({**authority, "attempt_id": "attempt-2"}, workspace_ref=frozen)
        committed = store.claims.load(thread.thread_id, claim_scope_id=scope_id)
        assert committed["runtime_authority"]["attempt_id"] == "attempt-2"
        assert committed["workspace_ref"] == frozen.to_record()
        before = claim_path.read_bytes()

        # 保留原目录实体可保证新目录不复用它的 inode。
        workspace.rename(workspace.with_name("retired-ws"))
        workspace.mkdir()
        replacement = freeze_workspace_ref(workspace)
        assert replacement is not None and replacement.root == frozen.root
        assert replacement.root_identity != frozen.root_identity
        with pytest.raises(ValueError, match="不能切换已冻结的工作目录"):
            publish_claim_runtime_authority({**authority, "attempt_id": "attempt-3"}, workspace_ref=replacement)

    assert claim_path.read_bytes() == before
