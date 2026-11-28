# LLM: 网关会话控制回归；stop子进程仅在测试侧以私有阶段事实区分准备和原行为5秒，不改变产品或原停止断言。
# 模块用途: 验证会话插话、停止、压缩与HTTP控制；修改子进程fixture时同时核异常/清理负例。
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.request
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_requires_nested_sandbox_exec = (
    pytest.mark.sandbox_capability("nested_sandbox_exec")
    if sys.platform == "darwin"
    else pytest.mark.skipif(False, reason="Linux POSIX PTY 不依赖 macOS Seatbelt")
)

from agent_py_agent.agent.agent_core.runtime.guidance import (
    acknowledge_injected_turn_input,
    inject_pending_guidance,
    mark_injected_turn_input_submitted,
)
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.backends import ModelResponse, get_backend
from agent_py_agent.agent.common.audit_activation import (
    AUDIT_SOURCE_ID_ATTR,
    AUDIT_SOURCE_OWNER_HOME_ATTR,
    AUDIT_SOURCE_WATCH_ID_ATTR,
    AUDIT_SOURCE_WORKER_ATTR,
    AUDIT_SOURCE_WORKER_KEY_ATTR,
    audit_source_worker_key,
)
from agent_py_agent.agent.concurrency.interrupt import (
    is_interrupted,
    register_interrupt_callback,
    register_interruptible,
)
from agent_py_agent.agent.conversation.authority import (
    CONVERSATION_REQUEST_ID_ATTR,
    CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR,
)
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    load_conversation_compact_source,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_checkpoint import committed_compact_checkpoint_chain
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE, CompactScope
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.runtime import (
    BackgroundRunRequest,
    _background_delivery_decision,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.control_operation_service import (
    execute_gateway_control_operation,
    gateway_control_operation_status_payload,
)
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    execute_gateway_conversation_control,
    steer_active_conversation_if_running,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths
from agent_py_agent.agent.gateway_parts.request_binding import (
    GatewayActiveTurnTransition,
    GatewayTaskBindingWriter,
)
from agent_py_agent.agent.gateway_parts.request_context import (
    GatewayAskRunContext,
    GatewayConversationContext,
)
from agent_py_agent.agent.gateway_parts.request_execution import _handle_gateway_request
from agent_py_agent.agent.gateway_parts.request_history import persist_gateway_assistant_result
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
from agent_py_agent.agent.ingestion import source_worker
from agent_py_agent.agent.ingestion.watch_state import (
    load_state,
    new_state,
    persist_state,
    state_dir,
    watch_id_for,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.settings.model_scope import selected_model_scope
from agent_py_agent.agent.subagents.models import TaskStatus
from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability
from agent_py_agent.tests._tool_runtime_harness import make_test_protocol_snapshot
from agent_py_agent.tests.test_model_profiles import add as add_model_profile


def _request(request_id: str, *, user: str = "u-1", conversation_id: str = "c-1") -> dict:
    return {
        "id": request_id,
        "request_id": request_id,
        "kind": "ask",
        "goal": "整理今天的资料",
        "created_at": time.time() - 30,
        "lease_started_at": time.time() - 20,
        "status": "processing",
        "user_id": user,
        "metadata": {"user_id": user, "channel": "feishu"},
        "conversation": {
            "channel": "feishu",
            "channel_conversation_id": conversation_id,
            "channel_user_id": user,
            "canonical_user_id": user,
        },
    }


def _scope(user: str = "u-1", conversation_id: str = "c-1") -> GatewayControlScope:
    return GatewayControlScope(user, "feishu", conversation_id)


# LLM: 停止测试必须通过正式 writer 发布临时 RuntimeDB 身份；仅 request 文件不能证明主执行权归属。
# 函数用途: 模拟 core 在模型前完成的绑定，不晋升任务链接、不调用模型或工具。
def _bind_live_main_request(agent, path):
    from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_authority

    payload = json.loads(path.read_text(encoding="utf-8"))
    request_id = payload["id"]
    payload["execution_attempt_id"] = "transport-" + request_id
    write_json_file(path, payload)
    thread = agent.conversation_store.threads.get_or_create(payload["conversation"])
    _bind_main_agent_authority(agent, RunParams(
        request_id=request_id, run_id=request_id, task_id=request_id,
        task_attributes={"conversation_thread_id": thread.thread_id},
        conversation_task_binding_callback=GatewayTaskBindingWriter(
            path, request_id, execution_attempt_id=payload["execution_attempt_id"],
        ),
    ))


# LLM: 插话准入必须持真实会话 claim；仅 processing 与 write-ahead 绑定不能模拟执行。
# 函数用途: 在临时原账里模拟前台已经取得车道，不调用模型、不伪造执行投影。
def _hold_foreground_lane(agent, path):
    payload = json.loads(path.read_text(encoding="utf-8"))
    owner = _resolve_request_agent(agent, payload)
    thread = owner.conversation_store.threads.get_or_create(payload["conversation"])
    GatewayTaskBindingWriter(path, payload["id"]).bind_conversation_claim(thread.thread_id)
    assert owner.conversation_store.claims.acquire({
        "thread_id": thread.thread_id, "task_id": f"gateway:{payload['id']}",
        "reason": "gateway_foreground_turn",
    })


def _command(text: str):
    command = parse_conversation_control(text)
    assert command is not None
    return command


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _native_test_capability(provider: str, endpoint: str) -> ProviderToolCapability:
    return ProviderToolCapability(
        provider=provider,
        endpoint=endpoint,
        model="test-model",
        stream=False,
        native_supported=True,
        evidence="test_backend_declares_native_tools",
    )


def _bind_durable_task(
    agent: SimpleAgent,
    task_id: str,
    *,
    user: str = "u-1",
    conversation_id: str = "c-1",
    goal: str = "整理持久后台资料",
    task_path: str = "",
):
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": user,
            "channel": "feishu",
            "channel_conversation_id": conversation_id,
            "channel_user_id": user,
            "now": time.time() - 40,
        }
    )
    link = agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": task_id,
            "goal": goal,
            "status": "active",
            "task_path": task_path,
            "now": time.time() - 30,
        }
    )
    return thread, link


def test_btw_targets_only_current_request(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    write_json_file(paths.processing / "req-2.json", _request("req-2", user="u-2"))

    scope = GatewayControlScope(
        "u-1",
        "feishu",
        "c-1",
        metadata={"message_id": "om-btw-1"},
    )
    result = execute_gateway_conversation_control(agent, paths, _command("/btw 先核对来源"), scope)

    assert result.ok is True
    assert result.request_id == "req-1"
    assert agent.conversation_store.guidance.pending("request", "req-1")[0].message == "先核对来源"
    assert agent.conversation_store.guidance.pending("request", "req-2") == []


def test_active_turn_guidance_replay_is_persistent_and_exactly_once(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-idempotent.json"
    write_json_file(request_path, _request("req-idempotent"))
    scope = GatewayControlScope(
        "u-1",
        "feishu",
        "c-1",
        metadata={
            "message_id": "channel-steer-idempotent",
            "expected_turn_id": "req-idempotent",
        },
    )

    first = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 保持同一回合并只保存一次"),
        scope,
    )
    request_path.unlink()
    paths.terminal.mkdir(parents=True, exist_ok=True)
    write_json_file(
        paths.terminal / "req-idempotent.json",
        {**_request("req-idempotent"), "status": "done", "turn_phase": "closed"},
    )
    replay_after_turn_disappeared = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 保持同一回合并只保存一次"),
        scope,
    )

    thread = agent.conversation_store.threads.resolve(
        channel="feishu",
        channel_conversation_id="c-1",
        channel_user_id="u-1",
    )
    assert thread is not None
    rows = agent.conversation_store.guidance.recent("request", "req-idempotent", limit=0)
    assert first.delivery_status == "unknown"
    assert replay_after_turn_disappeared.delivery_status == "rejected"
    assert [row.message for row in rows] == ["保持同一回合并只保存一次"]
    assert len({row.guidance_id for row in rows}) == 1


def test_active_turn_guidance_rejects_reused_message_id_with_different_input(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-conflict.json", _request("req-conflict"))
    scope = GatewayControlScope(
        "u-1",
        "feishu",
        "c-1",
        metadata={
            "message_id": "channel-steer-conflict",
            "expected_turn_id": "req-conflict",
        },
    )

    accepted = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 第一条内容"),
        scope,
    )
    conflict = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 被错误复用 ID 的另一条内容"),
        scope,
    )

    rows = agent.conversation_store.guidance.recent("request", "req-conflict", limit=0)
    assert accepted.delivery_status == "unknown"
    assert conflict.ok is False
    assert conflict.delivery_status == "rejected"
    assert [row.message for row in rows] == ["第一条内容"]


def test_active_turn_pending_receipt_is_unknown_until_exact_turn_ends(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-pending.json"
    write_json_file(request_path, _request("req-pending"))
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    message_id = "channel-steer-pending"
    scope = GatewayControlScope(
        "u-1",
        "feishu",
        "c-1",
        metadata={
            "message_id": message_id,
            "expected_turn_id": "req-pending",
        },
    )
    dedupe_key = control_service.active_turn_guidance_dedupe_key(scope)
    entry = agent.conversation_store.guidance.append_once(
        {
            "target_type": "request",
            "target_id": "req-pending",
            "message": "等待原请求写完回执",
            "sender": "u-1",
            "priority": "high",
            "delivery": "current_request",
            "metadata": {
                "kind": "active_turn_user_input",
                "record_in_transcript": True,
                "thread_id": thread.thread_id,
                "channel": "feishu",
                "conversation_id": "c-1",
                "channel_message_id": message_id,
                "expected_turn_id": "req-pending",
            },
        },
        dedupe_key=dedupe_key,
    )
    while_active = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 等待原请求写完回执"),
        scope,
    )
    request_path.unlink()
    paths.terminal.mkdir(parents=True, exist_ok=True)
    write_json_file(
        paths.terminal / "req-pending.json",
        {**_request("req-pending"), "status": "done", "turn_phase": "closed"},
    )
    after_turn = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 等待原请求写完回执"),
        scope,
    )

    assert while_active.delivery_status == "unknown"
    assert after_turn.delivery_status == "rejected"
    receipt = agent.conversation_store.guidance.receipt(dedupe_key)
    assert receipt is not None and receipt.status == "rejected"
    assert agent.conversation_store.guidance.pending("request", "req-pending") == []
    assert entry.guidance_id == receipt.entry.guidance_id


def test_pending_receipt_uses_its_exact_live_turn_when_global_projection_is_ambiguous(
    tmp_path,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-exact-a.json", _request("req-exact-a"))
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    scope = GatewayControlScope(
        "u-1",
        "feishu",
        "c-1",
        metadata={"message_id": "msg-exact-a", "expected_turn_id": "req-exact-a"},
    )
    dedupe_key = control_service.active_turn_guidance_dedupe_key(scope)
    agent.conversation_store.guidance.append_once(
        {
            "target_type": "request",
            "target_id": "req-exact-a",
            "message": "只能留在 A",
            "sender": "u-1",
            "metadata": {
                "kind": "active_turn_user_input",
                "thread_id": thread.thread_id,
                "channel": "feishu",
                "conversation_id": "c-1",
                "channel_message_id": "msg-exact-a",
                "expected_turn_id": "req-exact-a",
            },
        },
        dedupe_key=dedupe_key,
    )
    # A recovery conflict makes the global active projection ambiguous, but the receipt already
    # owns exact turn A and must not be rejected or rebound to B.
    write_json_file(paths.processing / "req-exact-b.json", _request("req-exact-b"))

    replay = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 只能留在 A"),
        scope,
    )

    receipt = agent.conversation_store.guidance.receipt(dedupe_key)
    assert replay.delivery_status == "unknown"
    assert replay.request_id == "req-exact-a"
    assert receipt is not None and receipt.status == "pending"


def test_ordinary_input_steers_only_the_matching_active_conversation(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    write_json_file(paths.processing / "req-2.json", _request("req-2", user="u-2"))
    _hold_foreground_lane(agent, paths.processing / "req-1.json")

    result = steer_active_conversation_if_running(
        agent,
        paths,
        message="顺便回答一句，原任务继续",
        scope=GatewayControlScope(
            "u-1",
            "feishu",
            "c-1",
            metadata={"message_id": "om-ordinary-1"},
        ),
    )
    missing = steer_active_conversation_if_running(
        agent,
        paths,
        message="另一个会话的消息",
        scope=GatewayControlScope("u-1", "feishu", "c-missing"),
    )

    assert result is not None and result.ok is True
    assert result.request_id == "req-1"
    pending = agent.conversation_store.guidance.pending("request", "req-1")
    assert [item.message for item in pending] == ["顺便回答一句，原任务继续"]
    assert pending[0].metadata["channel_message_id"] == "om-ordinary-1"
    assert agent.conversation_store.guidance.pending("request", "req-2") == []
    assert missing is None

    for path in paths.processing.glob("*.json"):
        path.unlink()
    _bind_durable_task(agent, "task-background-only")
    no_live_turn = steer_active_conversation_if_running(
        agent,
        paths,
        message="普通聊天仍要有自己的回复",
        scope=_scope(),
    )
    assert no_live_turn is None


@pytest.mark.parametrize("case", ["running", "finished", "other_task", "paused", "wrong_turn"])
def test_ordinary_input_can_join_exact_running_background_claim(tmp_path, case) -> None:
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    thread, link = _bind_durable_task(agent, "background-goal")
    store = agent.conversation_store
    claim = store.claims.acquire({
        "thread_id": thread.thread_id,
        "task_id": "different-task" if case == "other_task" else link.task_id,
        "reason": "thread_goal_continue", "lease_seconds": 300,
    })
    assert claim is not None
    if case == "finished":
        store.claims.finish({
            "thread_id": thread.thread_id, "claim_id": claim["claim_id"],
            "task_id": link.task_id, "status": "finished",
        })
    if case == "paused":
        store.tasks.update_status({"task_id": link.task_id, "status": "interrupted"})
    scope = GatewayControlScope("u-1", "feishu", "c-1", metadata={
        "message_id": "background-input", "expected_turn_id": "stale-turn" if case == "wrong_turn" else link.task_id,
    })
    result = steer_active_conversation_if_running(agent, paths, message="补充中文检索要求", scope=scope)
    if case != "running":
        assert result is None or not result.ok
        assert store.guidance.pending("task", link.task_id) == []
        return
    assert result is not None and result.ok and result.request_id == link.task_id
    entries = store.guidance.pending("task", link.task_id)
    assert len(entries) == 1 and entries[0].message == "补充中文检索要求"
    assert entries[0].metadata["record_in_transcript"] is True
    assert entries[0].metadata["expected_turn_id"] == link.task_id
    replay = steer_active_conversation_if_running(agent, paths, message="补充中文检索要求", scope=scope)
    assert replay is not None
    assert len(store.guidance.pending("task", link.task_id)) == 1
    # 接收不等于投递：用真实后台参数构造链走到模型提交和消费确认，防止运行时另造回合编号。
    from agent_py_agent.agent.agent_core.runtime.run_params import run_params_with_request_id
    from agent_py_agent.agent.conversation.runtime import _run_params
    from agent_py_agent.tests.test_runtime_guidance import _tool_loop_params

    seed = run_params_with_request_id(_run_params(
        thread.thread_id, BackgroundRunRequest(thread_id=thread.thread_id, task_id=link.task_id,
                                               reason="thread_goal_continue"), agent,
    ))
    params = _tool_loop_params(request_id=seed.request_id, task_id=seed.task_id,
                               attempt_id=seed.attempt_id, task_attributes=seed.task_attributes)
    assert inject_pending_guidance(agent, params)
    mark_injected_turn_input_submitted(agent, params)
    assert acknowledge_injected_turn_input(agent, params) == 1
    assert store.guidance.pending("task", link.task_id) == []
    assert inject_pending_guidance(agent, params) is False


def test_ordinary_input_follows_only_the_task_linked_to_the_live_turn(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            gateway_per_user_owner_scoping=False,
            my_agent_home=str(tmp_path / "linked-home"),
        ),
        tmp_path / "linked",
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    thread, _link = _bind_durable_task(agent, "task-linked")
    payload = _request("req-live")
    payload["conversation_runtime"] = {
        "thread_id": thread.thread_id,
        "task_id": "task-linked",
        "task_path": "",
    }
    write_json_file(paths.processing / "req-live.json", payload)
    _hold_foreground_lane(agent, paths.processing / "req-live.json")

    linked = steer_active_conversation_if_running(
        agent,
        paths,
        message="把新要求应用到当前工作",
        scope=_scope(),
    )

    assert linked is not None and linked.ok is True
    assert linked.request_id == "req-live"
    assert [
        item.message for item in agent.conversation_store.guidance.pending("task", "task-linked")
    ] == ["把新要求应用到当前工作"]
    assert agent.conversation_store.guidance.pending("request", "req-live") == []

    other_agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            gateway_per_user_owner_scoping=False,
            my_agent_home=str(tmp_path / "unrelated-home"),
        ),
        tmp_path / "unrelated",
    )
    other_paths = gateway_paths(other_agent)
    other_paths.processing.mkdir(parents=True, exist_ok=True)
    _bind_durable_task(other_agent, "task-unrelated")
    write_json_file(other_paths.processing / "req-chat.json", _request("req-chat"))
    _hold_foreground_lane(other_agent, other_paths.processing / "req-chat.json")

    unlinked = steer_active_conversation_if_running(
        other_agent,
        other_paths,
        message="这是当前聊天的新消息",
        scope=_scope(),
    )

    assert unlinked is not None and unlinked.ok is True
    assert unlinked.request_id == "req-chat"
    assert [
        item.message
        for item in other_agent.conversation_store.guidance.pending("request", "req-chat")
    ] == ["这是当前聊天的新消息"]
    assert other_agent.conversation_store.guidance.pending("task", "task-unrelated") == []


def test_ordinary_input_guidance_stays_inside_the_authenticated_owner(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            gateway_per_user_owner_scoping=True,
        ),
        tmp_path / "base",
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    alice_request = _request("req-alice", user="alice", conversation_id="chat-alice")
    bob_request = _request("req-bob", user="bob", conversation_id="chat-bob")
    write_json_file(paths.processing / "req-alice.json", alice_request)
    write_json_file(paths.processing / "req-bob.json", bob_request)
    _hold_foreground_lane(agent, paths.processing / "req-alice.json")

    result = steer_active_conversation_if_running(
        agent,
        paths,
        message="只属于 Alice 的新消息",
        scope=GatewayControlScope("alice", "feishu", "chat-alice"),
    )
    alice = _resolve_request_agent(agent, alice_request)
    bob = _resolve_request_agent(agent, bob_request)

    assert result is not None and result.ok is True
    assert [
        item.message for item in alice.conversation_store.guidance.pending("request", "req-alice")
    ] == ["只属于 Alice 的新消息"]
    assert bob.conversation_store.guidance.pending("request", "req-alice") == []
    assert agent.conversation_store.guidance.pending("request", "req-alice") == []


def test_gateway_cli_status_uses_the_same_owner_scope_as_gateway_ask(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            gateway_per_user_owner_scoping=True,
        ),
        tmp_path / "base",
    )
    paths = gateway_paths(agent)
    payload = {
        "user_id": "alice",
        "metadata": {"user_id": "alice", "channel": "gateway-cli"},
        "conversation": {
            "channel": "gateway-cli",
            "channel_conversation_id": "default",
            "channel_user_id": "alice",
            "canonical_user_id": "alice",
        },
    }
    owner_agent = _resolve_request_agent(agent, payload)
    thread = owner_agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "alice",
            "channel": "gateway-cli",
            "channel_conversation_id": "default",
            "channel_user_id": "alice",
        }
    )
    owner_agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-alice",
            "goal": "持续检查",
            "status": "active",
            "work_kind": "audit",
            "work_name": "Alice巡检",
            "duration_seconds": 3600,
            "cancellation_scope": "detached",
        }
    )

    status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/status"),
        GatewayControlScope("alice", "gateway-cli", "default"),
    )
    cleared = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit Alice巡检 clear"),
        GatewayControlScope("alice", "gateway-cli", "default"),
    )
    link = next(
        item
        for item in agent.conversation_store.tasks.list(thread.thread_id)
        if item.task_id == "audit-alice"
    )

    assert status.ok is True
    assert "Alice巡检" in status.message
    assert cleared.ok is True
    assert link.status == "cancelled"
    assert owner_agent is agent
    assert (
        agent.conversation_store.threads.resolve(
            channel="gateway-cli",
            channel_conversation_id="default",
            channel_user_id="alice",
        )
        is not None
    )


def test_btw_becomes_one_thread_user_message_after_model_accepts_it(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    scope = GatewayControlScope(
        "u-1",
        "feishu",
        "c-1",
        metadata={"message_id": "om-btw-accepted"},
    )
    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 改为先验证数据库迁移"),
        scope,
    )
    params = RunParams(request_id="req-1", run_id="req-1", task_id="req-1")
    params.tool_protocol_snapshot = make_test_protocol_snapshot(
        run_id="req-1",
        source_protocol="native",
    )
    params.live_archive_state = {}
    params.tool_context = []
    params.runtime_injections = []
    params.active_turn_user_inputs = []

    assert result.ok is True
    assert inject_pending_guidance(agent, params) is True
    assert mark_injected_turn_input_submitted(
        agent,
        params,
        provider_call_id="provider-call-btw",
    ) == 1
    assert acknowledge_injected_turn_input(agent, params) == 1
    assert acknowledge_injected_turn_input(agent, params) == 0

    thread = agent.conversation_store.threads.resolve(
        channel="feishu",
        channel_conversation_id="c-1",
        channel_user_id="u-1",
    )
    rows = agent.conversation_store.messages.recent(thread.thread_id, limit=0)
    assert [(row.role, row.content) for row in rows] == [("user", "改为先验证数据库迁移")]
    assert rows[0].channel_message_id == "om-btw-accepted"


@pytest.mark.parametrize("ok", [True, False])
def test_restarted_gateway_request_reports_progress_and_consumes_original_turn_steer_over_http(tmp_path, ok):
    from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest, _run_params
    from agent_py_agent.agent.gateway_parts.request_execution import (
        _configure_gateway_main_activity,
        _finalize_gateway_response,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import _finish_claimed_gateway_request
    from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter
    from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_id = "gwreq-recovered"
    path = paths.processing / f"{request_id}.json"
    write_json_file(path, _request(request_id))
    _bind_durable_task(agent, request_id)
    _hold_foreground_lane(agent, path)
    _bind_live_main_request(agent, path)
    request = json.loads(path.read_text(encoding="utf-8"))
    thread = agent.conversation_store.threads.get_or_create(request["conversation"])
    request.update(updated_at=1.0, status_message="正在压缩会话上下文", active_turn_recovery={
        "schema_version": "gateway_active_turn_recovery.v1", "request_id": request_id, "cause": "gateway_restart",
    })
    write_json_file(path, request)
    writer = BufferedChunkStreamWriter(paths.processing / f"{request_id}.chunks.jsonl", rich_transcript=True)
    _configure_gateway_main_activity(
        SimpleNamespace(agent=agent, on_chunk=writer, request_id=request_id, request=request, request_path=path),
        SimpleNamespace(thread_id=thread.thread_id, workspace_task=None),
    )
    server = GatewayHTTPServer(_free_port(), paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    client = NetworkGatewayObserver(SimpleNamespace(
        config=agent.config,
        gateway_request_identity=lambda: {"user_id": "u-1", "channel": "feishu"},
        gateway_network_headers=lambda: _http_host_headers(agent),
    ), f"http://127.0.0.1:{server.port}")
    try:
        writer.write_thinking("重启后继续当前任务", duration_seconds=1)
        writer.write_progress({"round": 340, "call_index": 0, "tool": "read_file", "phase": "started"}, "")
        status, progress = client.request_json("GET", f"/result/{request_id}")
        assert status == 202
        assert progress["status_phase"] == "tool"
        assert progress["status_message"] == "正在使用 read_file"
        assert progress["tool_rounds"] == 340
        assert progress["updated_at"] > 1.0
        persisted = json.loads(path.read_text(encoding="utf-8"))
        assert persisted["status_message"] == progress["status_message"]
        status, notices = client.request_json("POST", "/client/notices", {
            "conversation_id": "c-1", "after": 0, "event_after": 0,
            "client_capabilities": {"foreground_messages": True, "foreground_transcript": True, "display_checkpoints": True},
        })
        assert status == 200 and notices["ok"]
        events = notices["transcript_events"]
        assert {event["kind"] for event in events} >= {"thinking_completed", "tool_started"}
        assert all(event["request_id"].startswith("bg-main:") and event["gateway_request_id"] == request_id for event in events)

        status, receipt = client.request_json("POST", "/control", {
            "command": "/btw 改为先验证数据库迁移", "conversation_id": "c-1",
            "metadata": {"message_id": "after-restart-steer", "expected_turn_id": request_id},
        })
        assert status == 202 and receipt["control_state"] == "completed"
        assert receipt["delivery_status"] == "unknown"  # 消费确认必须等模型提交与 ACK。
        # bg-main 是显示编号，后台恢复参数仍保留原逻辑任务号；不能把它用作指导输入的机器身份。
        params = _run_params(thread.thread_id, BackgroundRunRequest(thread.thread_id, task_id=request_id), agent, thread=thread)
        assert params.request_id == request_id
        params.tool_protocol_snapshot = make_test_protocol_snapshot(run_id=request_id, source_protocol="native")
        params.live_archive_state, params.tool_context, params.runtime_injections, params.active_turn_user_inputs = {}, [], [], []
        assert inject_pending_guidance(agent, params)
        assert mark_injected_turn_input_submitted(agent, params, provider_call_id="recovered-provider-call") == 1
        assert acknowledge_injected_turn_input(agent, params) == 1
        assert not agent.conversation_store.guidance.pending("request", request_id)
        assert not agent.conversation_store.guidance.pending("task", request_id)
        users = [row for row in agent.conversation_store.messages.recent(thread.thread_id, limit=0) if row.role == "user"]
        assert [(row.content, row.channel_message_id) for row in users] == [("改为先验证数据库迁移", "after-restart-steer")]

        writer.write_progress({"round": 340, "call_index": 0, "tool": "read_file", "phase": "completed", "ok": True}, "")
        writer.close()
        response = {"id": request_id, "kind": "ask", "ok": ok, "status": "done" if ok else "failed",
                    "response": "任务已完成" if ok else "", "tool_rounds": 340}
        _finalize_gateway_response({
            "request_path": path, "request": request, "request_id": request_id, "started_at": time.time() - 3,
        }, response)
        _finish_claimed_gateway_request(paths, path, request_id, response,
                                       conversation_store=agent.conversation_store,
                                       expected_execution_attempt_id=request["execution_attempt_id"])
        status, result = client.request_json("GET", f"/result/{request_id}")
        assert status == 200 and result["ok"] is ok
        assert result["status"] == response["status"] and result["tool_rounds"] == 340
        assert result["status_phase"] == ("completed" if ok else "failed")
        assert result["status_message"] == ("已完成" if ok else "执行失败")
        assert not path.exists()
    finally:
        writer.close()
        server.stop()


def test_provider_ack_consumes_btw_after_exact_turn_enters_closing(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_id = "req-stop-after-provider"
    attempt_id = "attempt-stop-after-provider"
    request_path = paths.processing / f"{request_id}.json"
    request = _request(request_id)
    request["execution_attempt_id"] = attempt_id
    request["turn_phase"] = "open"
    write_json_file(request_path, request)
    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 先核对已进入模型的这句"),
        GatewayControlScope(
            "u-1",
            "feishu",
            "c-1",
            metadata={"message_id": "om-btw-stop-race"},
        ),
    )
    params = RunParams(
        request_id=request_id,
        run_id=request_id,
        task_id=request_id,
        attempt_id=attempt_id,
    )
    params.tool_protocol_snapshot = make_test_protocol_snapshot(
        run_id=request_id,
        source_protocol="native",
    )
    params.live_archive_state = {}
    params.tool_context = []
    params.runtime_injections = []
    params.active_turn_user_inputs = []
    params.active_turn_transition_callback = GatewayActiveTurnTransition(
        request_path,
        request_id,
        attempt_id,
    )

    assert result.ok is True
    assert inject_pending_guidance(agent, params) is True
    assert mark_injected_turn_input_submitted(
        agent,
        params,
        provider_call_id="provider-call-before-stop",
    ) == 1
    closing = dict(request)
    closing.update({"turn_phase": "closing", "cancel_requested": True})
    write_json_file(request_path, closing)

    assert acknowledge_injected_turn_input(agent, params) == 1
    assert agent.conversation_store.guidance.pending("request", request_id) == []


def test_goal_lifecycle_is_persistent_and_conversation_scoped(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)

    created = execute_gateway_conversation_control(
        agent, paths, _command("/goal 连续整理七天资料"), _scope()
    )
    viewed = execute_gateway_conversation_control(agent, paths, _command("/goal"), _scope())
    other_user = execute_gateway_conversation_control(
        agent, paths, _command("/goal"), _scope(user="u-2", conversation_id="c-2")
    )

    assert created.ok is True
    assert created.request_id.startswith("goal-task-")
    assert "连续整理七天资料" in viewed.message
    assert "运行中" in viewed.message
    assert other_user.message == "当前没有持续目标。"
    thread = agent.conversation_store.threads.resolve(
        channel="feishu", channel_conversation_id="c-1", channel_user_id="u-1"
    )
    assert thread is not None
    goal = agent.conversation_store.goals.load(thread.thread_id)
    assert goal is not None and goal.task_id == created.request_id and goal.status == "active"
    assert any(
        wake.reason == "thread_goal_continue" and wake.root_task_id == goal.task_id
        for wake in agent.conversation_store.wakes.pending()
    )

    paused = execute_gateway_conversation_control(agent, paths, _command("/goal pause"), _scope())
    assert paused.ok is True
    assert agent.conversation_store.goals.load(thread.thread_id).status == "paused"
    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}
    assert links[goal.task_id].status == "active"

    resumed = execute_gateway_conversation_control(agent, paths, _command("/goal resume"), _scope())
    assert resumed.ok is True
    assert agent.conversation_store.goals.load(thread.thread_id).status == "active"
    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}
    assert links[goal.task_id].status == "active"

    edited = execute_gateway_conversation_control(
        agent, paths, _command("/goal edit 改为连续整理十四天资料"), _scope()
    )
    assert edited.ok is True
    assert (
        agent.conversation_store.goals.load(thread.thread_id).objective == "改为连续整理十四天资料"
    )
    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}
    assert links[goal.task_id].goal == "改为连续整理十四天资料"

    cleared = execute_gateway_conversation_control(agent, paths, _command("/goal clear"), _scope())
    assert cleared.ok is True
    assert agent.conversation_store.goals.load(thread.thread_id) is None
    assert (
        execute_gateway_conversation_control(agent, paths, _command("/goal"), _scope()).message
        == "当前没有持续目标。"
    )


# LLM: 目录拒绝按真实owner身份与CAP-DIR规则验证，不把管理员外部项目权限当成普通用户权限。
# 函数用途: 断言无效目录在创建会话及Goal之前被拒绝。
@pytest.mark.parametrize("kind", ["external", "relative", "missing", "not_object", "remote"])
def test_goal_workspace_rejects_invalid_scope_before_creating_goal(tmp_path, kind) -> None:
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    home = agent.home_paths.owner_home_dir
    workspace = {"cwd": str(home), "roots": [str(home)]}
    if kind == "external":
        agent.config.my_agent_owner_kind = "user"
        workspace = {"cwd": str(tmp_path), "roots": [str(tmp_path)]}
    elif kind == "relative":
        workspace["cwd"] = "relative"
    elif kind == "missing":
        workspace["cwd"] = str(home / "missing")
    elif kind == "not_object":
        workspace = "invalid"
    elif kind == "remote":
        agent.config.my_agent_owner_provider = "remote"
    scope = GatewayControlScope("local-agent", "chat", "new-goal", workspace=workspace)
    result = execute_gateway_conversation_control(agent, gateway_paths(agent), _command("/goal 记录"), scope)
    assert result.ok is False
    assert result.error_code == "GATEWAY_WORKSPACE_INVALID"
    assert agent.conversation_store.threads.resolve(channel="chat", channel_conversation_id="new-goal", channel_user_id="local-agent") is None


def test_goal_workspace_does_not_retarget_existing_thread(tmp_path) -> None:
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    home = agent.home_paths.owner_home_dir
    original, incoming = home / "original", home / "incoming"
    original.mkdir()
    incoming.mkdir()
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "local-agent", "channel": "chat",
        "channel_conversation_id": "sticky", "channel_user_id": "local-agent",
        "cwd": str(original), "runtime_workspace_roots": [str(original)],
    })
    scope = GatewayControlScope("local-agent", "chat", "sticky", workspace={"cwd": str(incoming), "roots": [str(incoming)]})
    result = execute_gateway_conversation_control(agent, gateway_paths(agent), _command("/goal 记录"), scope)
    assert result.ok
    current = store.threads.load(thread.thread_id)
    assert current.cwd == str(original)
    assert current.runtime_workspace_roots == (str(original),)


def test_goal_conflict_cannot_initialize_old_goal_workspace(tmp_path) -> None:
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    scope = GatewayControlScope("local-agent", "chat", "old-goal")
    paths = gateway_paths(agent)
    assert execute_gateway_conversation_control(agent, paths, _command("/goal 旧目标"), scope).ok
    project = agent.home_paths.owner_home_dir / "new-project"
    project.mkdir()
    scope = GatewayControlScope("local-agent", "chat", "old-goal", workspace={"cwd": str(project)})
    rejected = execute_gateway_conversation_control(agent, paths, _command("/goal 新目标"), scope)
    assert rejected.error_code == "GOAL_STATE_CONFLICT"
    thread = agent.conversation_store.threads.resolve(channel="chat", channel_conversation_id="old-goal", channel_user_id="local-agent")
    assert thread.cwd == ""


def test_goal_rejects_second_unfinished_goal(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    first = execute_gateway_conversation_control(
        agent, paths, _command("/goal 第一件长期工作"), _scope()
    )
    second = execute_gateway_conversation_control(
        agent, paths, _command("/goal 第二件长期工作"), _scope()
    )

    assert first.ok is True
    assert second.ok is False
    assert "已有未结束" in second.message


def test_goal_name_does_not_create_second_executor_and_clear_is_exact(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)

    first = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/goal 7d 周报整理 整理并核对本周资料"),
        _scope(),
    )
    second = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/goal 2d 依赖升级 检查并升级依赖"),
        _scope(),
    )
    duplicate = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/goal 1d 周报整理 再建一个同名目标"),
        _scope(),
    )
    status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/status"),
        _scope(),
    )
    window_stop = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/stop"),
        _scope(),
    )
    cleared = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/goal 周报整理 clear"),
        _scope(),
    )
    thread = agent.conversation_store.threads.resolve(
        channel="feishu",
        channel_conversation_id="c-1",
        channel_user_id="u-1",
    )
    goals = agent.conversation_store.goals.list(thread.thread_id)

    assert first.ok is True and second.ok is False
    assert second.error_code == "GOAL_STATE_CONFLICT"
    assert duplicate.ok is False
    assert "周报整理" in status.message and "依赖升级" not in status.message
    assert "Goal：" in status.message
    assert window_stop.ok is True
    assert cleared.ok is True
    assert goals == []


def test_named_audit_survives_window_stop_and_clear_targets_only_that_audit(
    tmp_path,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-task-1",
            "goal": "逐条检查来源",
            "status": "active",
            "work_kind": "audit",
            "work_name": "安全巡检",
            "duration_seconds": 3600,
            "cancellation_scope": "detached",
        }
    )
    paths.processing.mkdir(parents=True, exist_ok=True)
    payload = _request("audit-task-1")
    payload["system_task"] = {
        "kind": "audit",
        "attributes": {
            "conversation_work_name": "安全巡检",
            "conversation_cancellation_scope": "detached",
        },
    }
    write_json_file(paths.processing / "audit-task-1.json", payload)

    window_stop = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/stop"),
        _scope(),
    )
    live_link = next(
        item
        for item in agent.conversation_store.tasks.list(thread.thread_id)
        if item.task_id == "audit-task-1"
    )
    stopped_request = json.loads(
        (paths.processing / "audit-task-1.json").read_text(encoding="utf-8")
    )
    status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/status"),
        _scope(),
    )
    cleared = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 安全巡检 clear"),
        _scope(),
    )
    link = next(
        item
        for item in agent.conversation_store.tasks.list(thread.thread_id)
        if item.task_id == "audit-task-1"
    )

    assert window_stop.ok is True
    assert stopped_request["cancel_requested"] is True
    assert live_link.status == "active"
    assert link.status == "cancelled"
    assert "Audit：" in status.message and "安全巡检" in status.message
    assert cleared.ok is True


def test_multiple_named_audits_are_listed_and_window_stop_only_stops_foreground(
    tmp_path,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    for task_id, name in (
        ("audit-auth", "登录巡检"),
        ("audit-net", "网络巡检"),
    ):
        agent.conversation_store.tasks.bind(
            {
                "thread_id": thread.thread_id,
                "task_id": task_id,
                "goal": f"持续执行{name}",
                "status": "active",
                "work_kind": "audit",
                "work_name": name,
                "duration_seconds": 3600,
                "cancellation_scope": "detached",
            }
        )
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "foreground.json", _request("foreground"))
    _bind_live_main_request(agent, paths.processing / "foreground.json")

    status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/status"),
        _scope(),
    )
    stopped = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/stop"),
        _scope(),
    )
    cleared = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 登录巡检 clear"),
        _scope(),
    )
    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}

    assert "登录巡检" in status.message and "网络巡检" in status.message
    assert stopped.ok is True and stopped.request_id == "foreground"
    assert cleared.ok is True
    assert links["audit-auth"].status == "cancelled"
    assert links["audit-net"].status == "active"


def test_global_status_counts_audit_elapsed_from_run_start_not_prepare_time(
    tmp_path,
    monkeypatch,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-elapsed",
            "goal": "检查来源",
            "status": "active",
            "work_kind": "audit",
            "work_name": "计时巡检",
            "now": 1_000.0,
            "duration_seconds": 600,
            "expires_at": 5_500.0,
            "cancellation_scope": "detached",
        }
    )
    monkeypatch.setattr(control_service.time, "time", lambda: 5_000.0)

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/status"),
        _scope(),
    )

    assert result.ok is True
    assert result.status is not None
    audit = next(item for item in result.status.durable_work if item.name == "计时巡检")
    assert audit.elapsed_seconds == 100.0


def test_audit_start_is_one_typed_control_action_without_model_receipt(
    tmp_path,
    monkeypatch,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    observed: dict[str, object] = {}

    def provision(_current_agent: object, **kwargs: object) -> dict[str, object]:
        observed["attrs"] = dict(kwargs.get("task_attributes") or {})
        return {"ok": True, "required": 1, "ready": 1, "waiting": 0}

    monkeypatch.setattr(source_worker, "provision_published_audit_source_workers", provision)

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 15m 现场巡检 按已经确认的来源持续研判"),
        _scope(),
    )
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    link = next(
        item
        for item in agent.conversation_store.tasks.list(thread.thread_id)
        if item.work_kind == "audit" and item.work_name == "现场巡检"
    )

    assert result.ok is True
    assert result.message == "Audit“现场巡检”已启动，1 路来源工作者均已就绪。"
    assert link.status == "active"
    assert link.duration_seconds == 15 * 60
    assert link.run_prompt == "按已经确认的来源持续研判"
    assert observed["attrs"]["conversation_task_id"] == link.task_id
    assert observed["attrs"]["conversation_request_id"] == link.task_id
    assert observed["attrs"]["audit_guarantee"] is True


def test_audit_start_reports_durable_activation_when_worker_probe_fails(
    tmp_path,
    monkeypatch,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)

    def fail_probe(_current_agent: object) -> dict[str, object]:
        raise RuntimeError("probe failed")

    monkeypatch.setattr(
        source_worker,
        "provision_published_audit_source_workers",
        fail_probe,
    )

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 15m 现场巡检 按已经确认的来源持续研判"),
        _scope(),
    )
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    link = next(
        item
        for item in agent.conversation_store.tasks.list(thread.thread_id)
        if item.work_kind == "audit" and item.work_name == "现场巡检"
    )

    assert result.ok is True
    assert result.request_id == link.task_id
    assert result.message == (
        "Audit“现场巡检”已启动；"
        "来源工作者状态暂时无法核验，系统会继续自动接管，可用 status 查看。"
    )
    assert link.status == "active"


def test_audit_help_status_and_exact_case_sensitive_selection(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    for task_id, name, pending in (
        ("audit-upper", "ABC", "正在比较两种新方案"),
        ("audit-lower", "abc", "正在检查另一份来源"),
    ):
        agent.conversation_store.tasks.bind(
            {
                "thread_id": thread.thread_id,
                "task_id": task_id,
                "goal": "原有生效要求" if name == "ABC" else "",
                "status": "preparing",
                "work_kind": "audit",
                "work_name": name,
                "pending_prompt": pending,
                "now": time.time() - 3600 if name == "ABC" else time.time(),
                "duration_seconds": 240 if name == "ABC" else None,
                "expires_at": time.time() + 240 if name == "ABC" else None,
                "effective_source_bindings": (
                    [
                        {
                            "source_id": "login-api",
                            "url": "https://logs.example.invalid/events",
                        },
                        {
                            "source_id": "payment-api",
                            "url": "https://billing.example.invalid/events",
                        },
                        {
                            "source_id": "host-file",
                            "url": "file:///private/logs/host.jsonl",
                        },
                    ]
                    if name == "ABC"
                    else []
                ),
                "cancellation_scope": "foreground",
            }
        )

    goal_result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/goal 1d 周报整理 整理今天的资料"),
        _scope(),
    )
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "foreground.json", _request("foreground"))
    help_result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit help"),
        _scope(),
    )
    global_status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/status"),
        _scope(),
    )
    exact = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit ABC status"),
        _scope(),
    )
    wrong_case = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit Abc status"),
        _scope(),
    )

    assert help_result.ok is True
    assert goal_result.ok is True
    assert "/audit <名称> prepare <内容>" in help_result.message
    assert "/audit <时长> <名称> <任务内容>" in help_result.message
    assert global_status.ok is True
    # 持久 Goal 已激活不代表模型调用已经启动；没有真实执行器时整体仍显示空闲。
    assert "状态：空闲" in global_status.message
    assert "ABC" in global_status.message and "abc" in global_status.message
    assert "准备中" in global_status.message
    assert "Goal：" in global_status.message and "周报整理" in global_status.message
    assert exact.ok is True
    assert "Audit：ABC" in exact.message
    assert "原有生效要求" in exact.message
    assert "正在比较两种新方案" in exact.message
    assert "来源：3（采集中 0，排空中 0，已准备 3，异常或缺岗 0）" in exact.message
    assert "待判积压：0" in exact.message
    assert "login-api（HTTP）｜已准备，尚未采集" in exact.message
    assert "host-file（文件）｜已准备，尚未采集" in exact.message
    assert "/private/logs" not in exact.message
    assert "audit-upper" not in exact.message
    assert str(tmp_path) not in exact.message
    assert wrong_case.ok is False
    assert "没有找到" in wrong_case.message

    agent.conversation_store.tasks.update_status(
        {"task_id": "audit-upper", "status": "active"}
    )
    active_without_workers = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit ABC status"),
        _scope(),
    )
    assert "来源：3（采集中 0，排空中 0，已准备 3，异常或缺岗 3）" in (
        active_without_workers.message
    )
    assert active_without_workers.message.count("等待来源工作者") == 3
    assert "已持续：1小时" not in active_without_workers.message


def test_audit_status_exposes_capacity_and_quota_facts_and_exact_resume(
    tmp_path,
    monkeypatch,
) -> None:
    from agent_py_agent.agent.agent_core.orchestration.dispatch import (
        capability_auto_sweep,
    )
    from agent_py_agent.agent.gateway_parts import audit_control_service
    from agent_py_agent.agent.ingestion import source_worker

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-capacity-visible",
            "goal": "持续研判已确认来源",
            "status": "active",
            "work_kind": "audit",
            "work_name": "容量巡检",
            "now": time.time() - 300,
            "duration_seconds": 3600,
            "expires_at": time.time() + 3300,
            "effective_source_bindings": [
                {
                    "source_id": "security-events",
                    "url": "https://logs.example.invalid/events",
                }
            ],
            "cancellation_scope": "detached",
        }
    )
    monkeypatch.setattr(
        audit_control_service,
        "audit_task_source_facts",
        lambda _agent, _audit_id: [
            {
                "source_id": "security-events",
                "source_url": "https://logs.example.invalid/events",
                "state_available": True,
                "collection_active": True,
                "closed": False,
                "audit_receipt": {"pending": 42},
                "source_worker": {"state": "awaiting_operator"},
                "capacity": {
                    "ingest_records_per_second": 5.5,
                    "oldest_pending_age_seconds": 125.0,
                    "processing_throughput": {"records_per_second": 3.25},
                    "processing_latency": {
                        "p50_seconds": 12.0,
                        "p95_seconds": 34.0,
                        "p99_seconds": 56.0,
                    },
                    "capacity_alert": {"active": True},
                },
            }
        ],
    )

    status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 容量巡检 status"),
        _scope(),
    )

    assert status.ok is True
    assert "来源：1（采集中 1，排空中 0，已准备 0，异常或缺岗 0）" in status.message
    assert "待判积压：42" in status.message
    assert "采集 5.50 条/秒，研判 3.25 条/秒" in status.message
    assert "最老待判：2分5秒" in status.message
    assert "P50 12秒，P95 34秒，P99 56秒" in status.message
    assert "容量告警：1 路；额度暂停：1 路" in status.message
    assert "模型额度耗尽，等待管理员恢复后执行 resume" in status.message

    monkeypatch.setattr(
        audit_control_service,
        "audit_task_source_facts",
        lambda _agent, _audit_id: [
            {
                "source_id": "security-events",
                "source_url": "https://logs.example.invalid/events",
                "state_available": True,
                "collection_active": False,
                "closed": False,
                "audit_receipt": {"pending": 42},
                "source_worker": {"state": "running"},
                "capacity": {},
            }
        ],
    )
    draining_status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 容量巡检 status"),
        _scope(),
    )
    assert "来源：1（采集中 0，排空中 1，已准备 0，异常或缺岗 0）" in (
        draining_status.message
    )
    assert "排空中，待判 42" in draining_status.message

    resumed: list[str] = []
    supervised: list[object] = []
    monkeypatch.setattr(
        source_worker,
        "resume_quota_blocked_source_workers",
        lambda _agent, audit_id: resumed.append(audit_id) or 1,
    )
    monkeypatch.setattr(
        capability_auto_sweep,
        "supervise_stalled_orphans",
        lambda current: supervised.append(current),
    )

    resume = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 容量巡检 resume"),
        _scope(),
    )

    assert resume.ok is True
    assert resumed == ["audit-capacity-visible"]
    assert supervised == [agent]
    assert "已恢复 1 个因额度耗尽暂停的来源工作者" in resume.message


def test_audit_status_does_not_count_a_settled_removed_source() -> None:
    from agent_py_agent.agent.gateway_parts.audit_control_service import (
        _audit_status_sources,
    )

    link = SimpleNamespace(
        effective_source_bindings=(
            {
                "source_id": "current-source",
                "url": "https://logs.example.invalid/current",
            },
        )
    )
    sources = _audit_status_sources(
        link,
        [
            {
                "source_id": "current-source",
                "source_url": "https://logs.example.invalid/current",
                "state_available": True,
                "closed": False,
                "audit_receipt": {"pending": 0},
            },
            {
                "source_id": "removed-settled-source",
                "source_url": "https://logs.example.invalid/removed-settled",
                "state_available": True,
                "closed": True,
                "audit_receipt": {"pending": 0},
            },
            {
                "source_id": "removed-draining-source",
                "source_url": "https://logs.example.invalid/removed-draining",
                "state_available": True,
                "closed": True,
                "audit_receipt": {"pending": 2},
            },
        ],
    )

    assert len(sources) == 2
    assert sources[0]["display_name"] == "current-source"
    assert sources[1]["source_id"] == "removed-draining-source"
    assert all(
        source.get("source_id") != "removed-settled-source" for source in sources
    )


def test_exact_audit_status_keeps_latest_completed_history_queryable(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-old",
            "goal": "旧一轮要求",
            "status": "completed",
            "work_kind": "audit",
            "work_name": "安全巡检",
            "now": 10.0,
            "cancellation_scope": "detached",
        }
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-latest",
            "goal": "最新一轮要求",
            "status": "completed",
            "work_kind": "audit",
            "work_name": "安全巡检",
            "now": 20.0,
            "cancellation_scope": "detached",
        }
    )

    status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 安全巡检 status"),
        _scope(),
    )
    clear = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 安全巡检 clear"),
        _scope(),
    )

    assert status.ok is True
    assert "状态：completed" in status.message
    assert "最新一轮要求" in status.message
    assert "旧一轮要求" not in status.message
    assert clear.ok is False
    assert "没有找到" in clear.message


def test_source_less_audit_background_close_fails_at_deadline_and_status_is_read_only(
    tmp_path,
) -> None:
    from agent_py_agent.agent.conversation.task_promotion import (
        complete_named_audit_task_if_settled,
    )

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-duration",
            "goal": "先准备数据源",
            "status": "preparing",
            "work_kind": "audit",
            "work_name": "时长核对",
            "now": 100.0,
            "cancellation_scope": "detached",
        }
    )
    activated = agent.conversation_store.audits.activate(
        {
            "task_id": "audit-duration",
            "goal": "监测三分钟",
            "duration_seconds": 180,
            "now": 1_000.0,
        }
    )
    assert activated is not None
    assert complete_named_audit_task_if_settled(agent, "audit-duration") is True

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 时长核对 status"),
        _scope(),
    )

    assert result.ok is True
    assert "状态：failed" in result.message
    assert "已持续：3分0秒" in result.message


def test_exact_audit_status_never_runs_terminal_reconciliation(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-read-only-status",
            "goal": "监测结束后等待后台排空",
            "status": "active",
            "work_kind": "audit",
            "work_name": "只读状态",
            "now": 100.0,
            "duration_seconds": 60,
            "expires_at": 160.0,
            "cancellation_scope": "detached",
        }
    )

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 只读状态 status"),
        _scope(),
    )
    link = agent.conversation_store.tasks.load("audit-read-only-status")

    assert result.ok is True
    assert "状态：active" in result.message
    assert link is not None and link.status == "active"


def test_audit_status_uses_exact_user_prompt_instead_of_derived_notes(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "audit-exact-user-prompt",
            "goal": "模型把地址写成 http://127.0.0.1.18931/pull",
            "effective_user_prompt": "读取 http://127.0.0.1:18931/pull",
            "status": "preparing",
            "work_kind": "audit",
            "work_name": "精确原文",
            "cancellation_scope": "detached",
        }
    )

    status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 精确原文 status"),
        _scope(),
    )

    assert status.ok is True
    assert "读取 http://127.0.0.1:18931/pull" in status.message
    assert "127.0.0.1.18931" not in status.message


def test_persisted_audit_clear_cannot_cross_authenticated_owner(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            gateway_per_user_owner_scoping=True,
        ),
        tmp_path / "base",
    )
    paths = gateway_paths(agent)
    owner_agents = {}
    for user in ("alice", "bob"):
        payload = _request(f"req-{user}", user=user, conversation_id="shared-chat-id")
        owner = _resolve_request_agent(agent, payload)
        owner_agents[user] = owner
        thread = owner.conversation_store.threads.get_or_create(
            {
                "canonical_user_id": user,
                "channel": "feishu",
                "channel_conversation_id": "shared-chat-id",
                "channel_user_id": user,
            }
        )
        owner.conversation_store.tasks.bind(
            {
                "thread_id": thread.thread_id,
                "task_id": f"audit-{user}",
                "goal": f"只属于 {user} 的要求",
                "status": "active",
                "work_kind": "audit",
                "work_name": "同名巡检",
                "duration_seconds": 3600,
                "cancellation_scope": "detached",
            }
        )

    cleared = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 同名巡检 clear"),
        GatewayControlScope("alice", "feishu", "shared-chat-id"),
    )
    alice_link = owner_agents["alice"].conversation_store.tasks.load("audit-alice")
    bob_link = owner_agents["bob"].conversation_store.tasks.load("audit-bob")

    assert cleared.ok is True
    assert alice_link is not None and alice_link.status == "cancelled"
    assert bob_link is not None and bob_link.status == "active"


def test_named_audit_clear_closes_sources_and_exact_descendant_tree(
    tmp_path,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    for task_id, name in (
        ("audit-auth-tree", "登录巡检"),
        ("audit-net-tree", "网络巡检"),
    ):
        agent.conversation_store.tasks.bind(
            {
                "thread_id": thread.thread_id,
                "task_id": task_id,
                "goal": f"持续执行{name}",
                "status": "active",
                "work_kind": "audit",
                "work_name": name,
                "duration_seconds": 3600,
                "cancellation_scope": "detached",
            }
        )
    owner_home = agent.home_paths.owner_home_dir

    def add_watch(task_id: str, suffix: str):
        source_url = f"http://source-{suffix}.example/events"
        state = new_state(
            owner_home,
            source_url,
            {"background_harvest": 0},
            watch_id=watch_id_for(owner_home, source_url, task_id),
        )
        state.audit_guarantee = True
        state.audit_root_task_id = task_id
        persist_state(state)
        return state

    auth_watch = add_watch("audit-auth-tree", "auth")
    net_watch = add_watch("audit-net-tree", "net")
    auth_watch.totals["spool_candidates"] = 3
    persist_state(auth_watch)
    auth_worker = agent.subagents.create_run(
        goal="consume auth",
        thought="",
        plan=[],
        parent_id="audit-auth-tree",
        root_id="audit-auth-tree",
        role="worker",
    )
    # Simulate a source runner result arriving after its watch was selected
    # for clear.  Ended source states must not escape exact Audit cancellation.
    auth_worker.status = TaskStatus.BLOCKED.value
    auth_worker.attributes = {
        **dict(auth_worker.attributes or {}),
        AUDIT_SOURCE_WORKER_ATTR: True,
        AUDIT_SOURCE_ID_ATTR: "auth",
        AUDIT_SOURCE_WATCH_ID_ATTR: auth_watch.watch_id,
        AUDIT_SOURCE_WORKER_KEY_ATTR: audit_source_worker_key(
            "audit-auth-tree",
            auth_watch.watch_id,
        ),
        AUDIT_SOURCE_OWNER_HOME_ATTR: str(owner_home),
        CONVERSATION_REQUEST_ID_ATTR: "audit-auth-tree",
    }
    agent.subagents.save(auth_worker)
    investigation = agent.subagents.create_run(
        goal="investigate auth finding",
        thought="",
        plan=[],
        parent_id=auth_worker.id,
        root_id="audit-auth-tree",
        role="worker",
    )
    investigation.status = TaskStatus.RUNNING.value
    agent.subagents.save(investigation)
    net_worker = agent.subagents.create_run(
        goal="consume net",
        thought="",
        plan=[],
        parent_id="audit-net-tree",
        root_id="audit-net-tree",
        role="worker",
    )
    net_worker.status = TaskStatus.RUNNING.value
    agent.subagents.save(net_worker)
    raw_spool = state_dir(owner_home) / f"{auth_watch.watch_id}.spool.ndjson"
    raw_spool.write_text('{"record":"preserved"}\n', encoding="utf-8")
    lease = state_dir(owner_home) / f"{auth_watch.watch_id}.worker-lease.json"
    lease.write_text('{"attempt_id":"old"}', encoding="utf-8")

    cleared = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 登录巡检 clear"),
        _scope(),
    )
    deadline = time.time() + 2.0
    while time.time() < deadline:
        statuses = {
            task.id: task.status
            for task in agent.subagents.list_runs()
        }
        if (
            statuses.get(auth_worker.id) == TaskStatus.CANCELLED.value
            and statuses.get(investigation.id) == TaskStatus.CANCELLED.value
        ):
            break
        time.sleep(0.01)

    auth_disk = load_state(owner_home, auth_watch.watch_id)
    net_disk = load_state(owner_home, net_watch.watch_id)
    assert cleared.ok is True
    assert auth_disk is not None and auth_disk.closed is True
    assert auth_disk.close_reason == "named_audit_clear"
    assert auth_disk.closed_at > 0
    assert auth_disk.close_pending_records == 3
    assert net_disk is not None and net_disk.closed is False
    assert agent.subagents.load(auth_worker.id).status == TaskStatus.CANCELLED.value
    assert agent.subagents.load(investigation.id).status == TaskStatus.CANCELLED.value
    assert agent.subagents.load(net_worker.id).status == TaskStatus.RUNNING.value
    assert not lease.exists()
    assert raw_spool.read_text(encoding="utf-8") == '{"record":"preserved"}\n'


def test_queued_named_audit_clear_is_owner_scoped(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.inbox.mkdir(parents=True, exist_ok=True)
    for request_id, user, conversation_id in (
        ("audit-alice", "alice", "chat-alice"),
        ("audit-bob", "bob", "chat-bob"),
    ):
        payload = _request(
            request_id,
            user=user,
            conversation_id=conversation_id,
        )
        payload["system_task"] = {
            "kind": "audit",
            "attributes": {
                "conversation_work_name": "安全巡检",
                "conversation_cancellation_scope": "detached",
            },
        }
        write_json_file(paths.inbox / f"{request_id}.json", payload)

    cleared = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/audit 安全巡检 clear"),
        _scope(user="alice", conversation_id="chat-alice"),
    )
    alice = json.loads((paths.inbox / "audit-alice.json").read_text(encoding="utf-8"))
    bob = json.loads((paths.inbox / "audit-bob.json").read_text(encoding="utf-8"))

    assert cleared.ok is True and cleared.request_id == "audit-alice"
    assert alice["cancel_requested"] is True
    assert bob.get("cancel_requested") is not True


def test_stop_pauses_active_goal_without_deleting_it(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    created = execute_gateway_conversation_control(
        agent, paths, _command("/goal 持续完成数据整理"), _scope()
    )
    thread = agent.conversation_store.threads.resolve(
        channel="feishu", channel_conversation_id="c-1", channel_user_id="u-1"
    )
    paths.processing.mkdir(parents=True, exist_ok=True)
    payload = _request("req-live-goal")
    payload["conversation_runtime"] = {
        "thread_id": thread.thread_id,
        "task_id": created.request_id,
        "task_path": "",
    }
    write_json_file(paths.processing / "req-live-goal.json", payload)

    stopped = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())

    goal = agent.conversation_store.goals.load(thread.thread_id)
    assert created.ok is True and stopped.ok is True
    assert goal is not None and goal.status == "paused"
    assert goal.transition["source"] == "user_control"
    assert goal.task_id == created.request_id


def test_stop_also_pauses_goal_between_model_turns(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    created = execute_gateway_conversation_control(
        agent, paths, _command("/goal 持续完成数据整理"), _scope()
    )
    thread = agent.conversation_store.threads.resolve(
        channel="feishu", channel_conversation_id="c-1", channel_user_id="u-1"
    )

    stopped = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/stop"),
        _scope(),
    )

    goal = agent.conversation_store.goals.load(thread.thread_id)
    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}
    assert stopped.ok is True
    assert goal is not None and goal.status == "paused"
    assert goal.transition["source"] == "user_control"
    assert links[created.request_id].status == "interrupted"


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX PTY 生命周期")
@pytest.mark.parametrize("command,stop_resource", [("/goal pause", False), ("/goal clear", False), ("/stop", True)])
@_requires_nested_sandbox_exec
def test_goal_and_task_resource_controls_are_independent(tmp_path, command, stop_resource):
    import shlex
    import sys

    from agent_py_agent.agent.tooling.pty_sessions import pty_session_registry

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    created = execute_gateway_conversation_control(agent, paths, _command("/goal 持续整理资料"), _scope())
    thread = agent.conversation_store.threads.resolve(
        channel="feishu", channel_conversation_id="c-1", channel_user_id="u-1",
    )
    scope = {"owner_home": str(agent.home_paths.owner_home_dir), "session_id": thread.thread_id,
             "root_task_id": created.request_id, "task_id": f"gateway:{created.request_id}",
             "run_id": "finished-turn", "attempt_id": "finished-attempt"}
    shell = f"{shlex.quote(sys.executable)} -c 'import time; time.sleep(60)'"
    sessions = []
    try:
        current = pty_session_registry.start(shell, tmp_path, run_scope=scope)
        sessions.append(current)
        other = pty_session_registry.start(shell, tmp_path, run_scope={**scope, "root_task_id": "other-task"})
        sessions.append(other)
        from agent_py_agent.agent.conversation.control_commands import (
            conversation_request_interrupt_name,
        )

        with register_interruptible(conversation_request_interrupt_name(created.request_id)):
            result = execute_gateway_conversation_control(agent, paths, _command(command), _scope())
            assert is_interrupted() is stop_resource
        assert result.ok
        if stop_resource:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and not (current.termination and current.termination.confirmed):
                time.sleep(0.02)
            assert current.termination and current.termination.confirmed
            assert current.process.poll() is not None
        else:
            assert current.process.poll() is None and current.termination is None
            assert agent.conversation_store.tasks.load(created.request_id).status == "active"
        assert other.process.poll() is None
    finally:
        for session in sessions:
            pty_session_registry.close(session.session_id)


def test_first_work_tool_does_not_resume_explicitly_paused_goal(tmp_path) -> None:
    from agent_py_agent.agent.conversation.runtime import ensure_goal_progress_continuation
    from agent_py_agent.agent.conversation.task_promotion import (
        promote_current_conversation_task,
    )

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    created = execute_gateway_conversation_control(
        agent, paths, _command("/goal 持续完成数据整理"), _scope()
    )
    thread = agent.conversation_store.threads.resolve(
        channel="feishu", channel_conversation_id="c-1", channel_user_id="u-1"
    )
    paths.processing.mkdir(parents=True, exist_ok=True)
    payload = _request("req-live-goal")
    payload["conversation_runtime"] = {
        "thread_id": thread.thread_id,
        "task_id": created.request_id,
        "task_path": "",
    }
    write_json_file(paths.processing / "req-live-goal.json", payload)
    stopped = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())
    attrs = {
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": created.request_id,
    }
    agent._current_run_params = RunParams(
        request_id="req-resume",
        run_id="req-resume",
        task_id="req-resume",
        source="gateway",
        task_attributes=attrs,
    )
    try:
        selected = promote_current_conversation_task(agent)
        scheduled = ensure_goal_progress_continuation(
            agent, thread_id=thread.thread_id, task_id=created.request_id,
        )
    finally:
        del agent._current_run_params

    goal = agent.conversation_store.goals.load(thread.thread_id)
    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}
    assert stopped.ok is True
    assert selected is None
    assert goal is not None and goal.status == "paused" and goal.task_id == created.request_id
    assert links[created.request_id].status == "interrupted"
    assert scheduled is False


def test_first_work_after_explicit_resume_keeps_goal_workspace(tmp_path) -> None:
    from agent_py_agent.agent.conversation.task_promotion import (
        promote_current_conversation_task,
    )

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    created = execute_gateway_conversation_control(
        agent, paths, _command("/goal 持续完成数据整理"), _scope()
    )
    thread = agent.conversation_store.threads.resolve(
        channel="feishu", channel_conversation_id="c-1", channel_user_id="u-1"
    )
    task_root = tmp_path / "tasks" / "2026-07-16" / "resume-demo"
    task_root.mkdir(parents=True)
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": created.request_id,
            "goal": "持续完成数据整理",
            "task_path": str(task_root),
            "status": "active",
        }
    )
    paths.processing.mkdir(parents=True, exist_ok=True)
    payload = _request("req-live-goal")
    payload["conversation_runtime"] = {
        "thread_id": thread.thread_id,
        "task_id": created.request_id,
        "task_path": str(task_root),
    }
    write_json_file(paths.processing / "req-live-goal.json", payload)
    execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())
    resumed = execute_gateway_conversation_control(agent, paths, _command("/goal resume"), _scope())
    assert resumed.ok
    attrs = {
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": created.request_id,
        "run_workspace": {
            "task_root": str(task_root),
            "output_dir": str(task_root / "output"),
            "work_dir": str(task_root / "work"),
        },
    }
    agent._current_run_params = RunParams(
        request_id="req-resume-tool",
        run_id="req-resume-tool",
        task_id="req-resume-tool",
        source="gateway",
        task_attributes=attrs,
    )
    try:
        result = promote_current_conversation_task(agent)
    finally:
        del agent._current_run_params

    goal = agent.conversation_store.goals.load(thread.thread_id)
    assert result is not None and result.task_id == created.request_id
    assert result.task_path == str(task_root)
    assert goal is not None and goal.status == "active"
    assert goal.task_id == created.request_id


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("goal_status", ["active", "paused", "absent"])
def test_turn_interrupt_keeps_goal_and_resources_and_only_active_goal_wakes(
    tmp_path, monkeypatch, live, goal_status,
) -> None:
    from agent_py_agent.agent.conversation.control_commands import (
        conversation_request_interrupt_name,
    )

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    created = execute_gateway_conversation_control(agent, paths, _command("/goal 整理数据"), _scope())
    store = agent.conversation_store
    thread = store.tasks.thread_for(created.request_id)
    goal = store.goals.load(thread.thread_id)
    if goal_status == "paused":
        goal = store.goals.update({"thread_id": thread.thread_id, "goal_id": goal.goal_id, "status": "paused"})
    elif goal_status == "absent":
        store.goals.delete(thread.thread_id, expected_goal_id=goal.goal_id)
    for wake in store.wakes.pending():
        store.wakes.mark_handled(wake.wake_signal_id)
    if live:
        paths.processing.mkdir(parents=True, exist_ok=True)
        payload = _request("req-interrupt-goal")
        payload["conversation_runtime"] = {
            "thread_id": thread.thread_id, "task_id": goal.task_id, "task_path": "",
        }
        write_json_file(paths.processing / "req-interrupt-goal.json", payload)
    monkeypatch.setattr(control_service, "_cancel_request_execution",
                        lambda *a, **k: pytest.fail("本轮中断不得取消目标子树"))
    with register_interruptible(conversation_request_interrupt_name(goal.task_id)):
        interrupted = execute_gateway_conversation_control(agent, paths, _command("/interrupt"), _scope())
        assert is_interrupted()
    assert interrupted.ok, interrupted.message
    current = store.goals.load(thread.thread_id)
    if goal_status == "absent":
        assert current is None
    else:
        assert current.status == goal_status and current.revision == goal.revision
    assert store.tasks.load(goal.task_id).status == "active"
    wakes = store.wakes.pending()
    if goal_status == "active":
        assert "目标仍在进行" in interrupted.message
        assert len(wakes) == 1 and wakes[0].root_task_id == goal.task_id
        assert wakes[0].reason == "thread_goal_continue"
    else:
        assert not wakes


def test_interrupt_without_live_turn_does_not_start_goal(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    execute_gateway_conversation_control(agent, paths, _command("/goal 整理资料"), _scope())
    for wake in agent.conversation_store.wakes.pending():
        agent.conversation_store.wakes.mark_handled(wake.wake_signal_id)
    result = execute_gateway_conversation_control(agent, paths, _command("/interrupt"), _scope())
    assert not result.ok
    assert not agent.conversation_store.wakes.pending()


def test_btw_on_goal_keeps_goal_continuation_reason(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    created = execute_gateway_conversation_control(
        agent, paths, _command("/goal 持续完成数据整理"), _scope()
    )

    steered = execute_gateway_conversation_control(
        agent, paths, _command("/btw 先处理今天新增的数据"), _scope()
    )

    assert created.ok is True and steered.ok is True
    wakes = [
        item
        for item in agent.conversation_store.wakes.pending()
        if item.root_task_id == created.request_id
    ]
    assert wakes
    assert all(item.reason == "thread_goal_continue" for item in wakes)
    assert any(item.metadata.get("guidance_id") for item in wakes)


def test_btw_follows_durable_task_after_initial_request_finished(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread, _link = _bind_durable_task(agent, "req-background")
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-chat.json", _request("req-chat"))

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 最终预算控制在四百元内"),
        _scope(),
    )

    assert result.ok is True
    assert result.request_id == "req-background"
    assert agent.conversation_store.guidance.pending("request", "req-chat") == []
    guidance = agent.conversation_store.guidance.pending("task", "req-background")
    assert [item.message for item in guidance] == ["最终预算控制在四百元内"]
    wakes = agent.conversation_store.wakes.pending()
    assert any(
        item.thread_id == thread.thread_id
        and item.root_task_id == "req-background"
        and item.reason == "user_guidance"
        for item in wakes
    )
    deliver, reason = _background_delivery_decision(
        agent,
        BackgroundRunRequest(
            thread_id=thread.thread_id,
            task_id="req-background",
            reason="user_guidance",
        ),
    )
    assert deliver is False
    assert reason == "user_guidance_applied_internal"


def test_selected_task_is_persisted_on_the_live_gateway_request(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-turn.json"
    write_json_file(request_path, _request("req-turn"))
    thread, link = _bind_durable_task(agent, "task-existing")
    agent._current_run_params = RunParams(
        request_id="req-turn",
        run_id="req-turn",
        task_id="req-turn",
        task_attributes={"conversation_thread_id": thread.thread_id},
        conversation_task_binding_callback=GatewayTaskBindingWriter(request_path, "req-turn"),
    )
    try:
        from agent_py_agent.agent.conversation.task_promotion import (
            bind_current_conversation_workspace,
        )

        selected = bind_current_conversation_workspace(agent, link.task_id)
    finally:
        del agent._current_run_params

    payload = json.loads(request_path.read_text(encoding="utf-8"))
    assert selected is not None
    assert payload["conversation_runtime"] == {
        "request_id": "req-turn",
        "thread_id": thread.thread_id,
        "task_id": "task-existing",
        "task_path": selected.task_path,
    }
    assert selected.task_path


def test_same_request_can_reenter_two_completed_workspaces_without_reviving_old_runs(tmp_path) -> None:
    from agent_py_agent.agent.conversation.task_promotion import bind_current_conversation_workspace

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path,
    )
    thread, placeholder = _bind_durable_task(agent, "req-reentry")
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-reentry.json"
    write_json_file(request_path, _request("req-reentry"))
    roots = {}
    for label in ("a", "b"):
        root = Path(agent.home_paths.owner_home_dir) / "tasks" / label
        (root / "output").mkdir(parents=True)
        (root / "work").mkdir()
        roots[label] = root
        agent.conversation_store.tasks.bind({
            "thread_id": thread.thread_id, "task_id": f"old-{label}",
            "goal": f"历史工作 {label}", "status": "completed", "task_path": str(root),
        })
    agent.conversation_store.tasks.select_workspace_task({
        "thread_id": thread.thread_id, "task_id": placeholder.task_id,
    })
    params = RunParams(
        request_id="req-reentry", run_id="req-reentry", task_id="req-reentry",
        root_user_prompt="核对项目里的测试，再更新之前的交接文档。",
        task_attributes={"conversation_thread_id": thread.thread_id, "conversation_task_id": "req-reentry"},
        conversation_task_binding_callback=GatewayTaskBindingWriter(request_path, "req-reentry"),
    )
    agent._current_run_params = params
    visited = []
    try:
        for label in ("a", "b", "a", "b", "a"):
            selected = bind_current_conversation_workspace(agent, f"old-{label}")
            assert selected is not None
            assert selected.task_id not in visited
            visited.append(selected.task_id)
            assert selected.task_path == str(roots[label])
            replay = bind_current_conversation_workspace(agent, f"old-{label}")
            assert replay is not None and replay.task_id == selected.task_id
            link = agent.conversation_store.tasks.load(selected.task_id)
            assert link.status == "active"
            payload = json.loads(request_path.read_text(encoding="utf-8"))
            assert payload["conversation_runtime"]["task_id"] == selected.task_id
            assert params.task_attributes["run_workspace"]["task_root"] == str(roots[label])
    finally:
        del agent._current_run_params
    links = {link.task_id: link for link in agent.conversation_store.tasks.list(thread.thread_id)}
    # Wave7要求旧根保留真实继任边，不能仍声称completed；切走而尚无下一代时只能interrupted。
    assert links["old-a"].status == links["old-b"].status == "superseded"
    assert [links[task_id].status for task_id in visited[:-1]] == [
        "superseded", "superseded", "superseded", "interrupted",
    ]
    assert links[visited[-1]].status == "active"
    assert links["old-a"].superseded_by_task_id == visited[0]
    assert links["old-b"].superseded_by_task_id == visited[1]
    for link in links.values():
        if link.status == "superseded" and link.task_path:
            successor = links[link.superseded_by_task_id]
            assert successor.thread_id == link.thread_id and successor.task_path == link.task_path


def test_workspace_switch_interrupts_prior_generation_without_dangling_successor():
    from agent_py_agent.agent.conversation.task_promotion import _supersede_prior_current

    requests = []
    prior = SimpleNamespace(task_id="prior", status="active", task_path="/owner/tasks/a")
    store = SimpleNamespace(tasks=SimpleNamespace(
        active_report=lambda _thread: ([prior], []),
        update_status=lambda request: requests.append(request) or prior,
    ))
    assert _supersede_prior_current(store, "thread", "prior", "next")
    assert requests == [{"task_id": "prior", "status": "interrupted"}]


@pytest.mark.parametrize("status", ["completed", "cancelled", "interrupted", "unknown", "SUPERSEDED"])
def test_workspace_reentry_does_not_skip_other_terminal_or_unknown_successor(status) -> None:
    import hashlib

    from agent_py_agent.agent.conversation.task_promotion import _terminal_successor_task_id

    derived = "req-reentry-continue-" + hashlib.sha256(b"old-a").hexdigest()[:8]
    rows = [
        SimpleNamespace(task_id="req-reentry", task_path="/owner/tasks/b", status="active"),
        SimpleNamespace(task_id=derived, task_path="/owner/tasks/a", status=status),
    ]
    store = SimpleNamespace(tasks=SimpleNamespace(
        link_report=lambda _thread, task_id: (next((row for row in rows if row.task_id == task_id), None), None),
        context_report=lambda _thread, **_kwargs: ([], [], [], {'history_positions': len(rows)})))
    assert _terminal_successor_task_id(
        store, "thread", base_id="req-reentry", source_id="old-a", task_path="/owner/tasks/a",
    ) == ""


# LLM: 仅同路径终态根允许跨completed/interrupted/superseded代；其它路径与原A→B→A状态门保持。
# 函数用途: 验证后继槽位推进与幂等复用的结构化边界。
@pytest.mark.parametrize('base_status', ['completed', 'interrupted', 'superseded'])
@pytest.mark.parametrize('prior_status', ['completed', 'interrupted', 'superseded'])
def test_terminal_root_reuses_active_visit_after_prior_finished(base_status, prior_status):
    import hashlib

    from agent_py_agent.agent.conversation.task_promotion import _terminal_successor_task_id

    derived = 'root-continue-' + hashlib.sha256(b'root').hexdigest()[:8]
    rows = [SimpleNamespace(task_id='root', task_path='/owner/tasks/a', status=base_status),
            SimpleNamespace(task_id=derived, task_path='/owner/tasks/a', status=prior_status),
            SimpleNamespace(task_id=derived + '-visit-2', task_path='/owner/tasks/a', status='active')]
    store = SimpleNamespace(tasks=SimpleNamespace(
        link_report=lambda _thread, task_id: (next((row for row in rows if row.task_id == task_id), None), None),
        context_report=lambda _thread, **_kwargs: ([], [], [], {'history_positions': len(rows)})))
    assert _terminal_successor_task_id(store, 'thread', base_id='root', source_id='root',
                                      task_path='/owner/tasks/a') == derived + '-visit-2'


# LLM: 后继failed/cancelled/未知/大写别名均非可跳过前代，跨路径也必须拒绝；不放宽原测试。
# 函数用途: 为同路径终态根保留失败关闭和路径隔离。
@pytest.mark.parametrize('status', ['failed', 'cancelled', 'mystery_state', 'SUPERSEDED'])
@pytest.mark.parametrize('same_path', [True, False])
def test_terminal_root_still_rejects_unsafe_successor(status, same_path):
    import hashlib

    from agent_py_agent.agent.conversation.task_promotion import _terminal_successor_task_id

    derived = 'root-continue-' + hashlib.sha256(b'root').hexdigest()[:8]
    rows = [SimpleNamespace(task_id='root', task_path='/owner/tasks/a', status='completed'),
            SimpleNamespace(task_id=derived, task_path='/owner/tasks/a' if same_path else '/other', status=status)]
    store = SimpleNamespace(tasks=SimpleNamespace(
        link_report=lambda _thread, task_id: (next((row for row in rows if row.task_id == task_id), None), None),
        context_report=lambda _thread, **_kwargs: ([], [], [], {'history_positions': len(rows)})))
    assert _terminal_successor_task_id(store, 'thread', base_id='root', source_id='root', task_path='/owner/tasks/a') == ''


def test_selected_task_reuses_the_single_thread_history_without_guidance_copy(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    thread, link = _bind_durable_task(agent, "task-existing")
    current_message = "继续第二步，只做数据库评分、衰减和对应测试。"
    agent.conversation_store.messages.append(
        {
            "thread_id": thread.thread_id,
            "role": "user",
            "content": current_message,
            "channel": "feishu",
            "metadata": {"gateway_request_id": "req-followup-2"},
        }
    )
    attrs = {
        "conversation_thread_id": thread.thread_id,
        CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR: True,
    }
    agent._current_run_params = RunParams(
        request_id="req-followup-2",
        run_id="req-followup-2",
        task_id="req-followup-2",
        source="gateway",
        root_user_prompt=current_message,
        task_attributes=attrs,
    )
    try:
        from agent_py_agent.agent.conversation.task_promotion import (
            bind_current_conversation_workspace,
        )

        first = bind_current_conversation_workspace(agent, link.task_id)
        second = bind_current_conversation_workspace(agent, link.task_id)
    finally:
        del agent._current_run_params

    agent.conversation_store.messages.append(
        {
            "thread_id": thread.thread_id,
            "role": "user",
            "content": "同一会话的下一条消息",
            "channel": "feishu",
            "metadata": {"gateway_request_id": "req-next"},
        }
    )
    from agent_py_agent.agent.conversation.background_context import (
        prepare_background_context,
        render_background_context,
    )
    from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest

    background_context = render_background_context(
        prepare_background_context(
            agent=agent,
            store=agent.conversation_store,
            thread=thread,
            request=BackgroundRunRequest(
                thread_id=thread.thread_id,
                task_id=link.task_id,
                reason="scheduled_progress_report",
            ),
        )
    )
    assert first is not None and second is not None
    assert attrs["conversation_task_id"] == link.task_id
    assert agent.conversation_store.guidance.recent("task", link.task_id, limit=0) == []
    assert current_message in background_context
    assert "同一会话的下一条消息" in background_context


def test_linked_live_request_controls_exact_task_and_status_turn(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_name="MiniMax-M2.7",
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    thread, _link = _bind_durable_task(agent, "task-selected", goal="较早的总任务")
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-unrelated-newer",
            "goal": "不应被本轮控制选中的任务",
            "status": "active",
            "now": time.time() + 30,
        }
    )
    payload = _request("req-current-turn")
    payload["goal"] = "继续完成当前第五步"
    payload["conversation_runtime"] = {
        "thread_id": thread.thread_id,
        "task_id": "task-selected",
        "task_path": "",
    }
    write_json_file(paths.processing / "req-current-turn.json", payload)

    steered = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 先把当前第五步的兼容性补齐"),
        _scope(),
    )
    result = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())

    assert steered.ok is True and steered.request_id == "req-current-turn"
    assert [
        item.message for item in agent.conversation_store.guidance.pending("task", "task-selected")
    ] == ["先把当前第五步的兼容性补齐"]
    assert agent.conversation_store.guidance.pending("task", "task-unrelated-newer") == []
    assert agent.conversation_store.wakes.pending() == []
    assert result.request_id == "task-selected"
    assert result.status is not None
    assert result.status.task == "继续完成当前第五步"


def test_btw_keeps_same_task_across_foreground_to_background_handoff(tmp_path, monkeypatch) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    thread, _link = _bind_durable_task(agent, "task-root")
    request_path = paths.processing / "req-live.json"
    payload = _request("req-live")
    payload["conversation_runtime"] = {
        "thread_id": thread.thread_id,
        "task_id": "task-root",
        "task_path": "",
    }
    write_json_file(request_path, payload)
    real_target = control_service._active_control_target

    def finish_foreground_after_target_lookup(base_agent, gateway_paths_value, scope):
        target = real_target(base_agent, gateway_paths_value, scope)
        request_path.unlink()
        return target

    monkeypatch.setattr(
        control_service,
        "_active_control_target",
        finish_foreground_after_target_lookup,
    )

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 继续补齐同一个任务的边界测试"),
        _scope(),
    )

    assert result.ok is True
    assert result.request_id == "task-root"
    assert [
        item.message for item in agent.conversation_store.guidance.pending("task", "task-root")
    ] == ["继续补齐同一个任务的边界测试"]
    wakes = agent.conversation_store.wakes.pending()
    assert len(wakes) == 1
    assert wakes[0].root_task_id == "task-root"
    assert wakes[0].reason == "user_guidance"


def test_linked_request_without_a_verifiable_path_is_not_treated_as_retired() -> None:
    linked = control_service._GatewayRequestRecord(
        None,
        {
            "id": "req-live",
            "conversation_runtime": {"task_id": "task-root"},
        },
    )

    assert control_service._linked_request_target_state(linked, "task-root") == "unavailable"


def test_stop_linked_durable_task_also_interrupts_live_turn(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    thread, _link = _bind_durable_task(agent, "task-root")
    request_path = paths.processing / "req-live.json"
    payload = _request("req-live")
    payload["conversation_runtime"] = {
        "thread_id": thread.thread_id,
        "task_id": "task-root",
        "task_path": "",
    }
    write_json_file(request_path, payload)
    ready = [threading.Event(), threading.Event()]
    observed = [threading.Event(), threading.Event()]

    def worker(index: int, request_id: str) -> None:
        with register_interruptible(f"conversation-request:{request_id}"):
            ready[index].set()
            while not is_interrupted():
                time.sleep(0.01)
            observed[index].set()

    workers = [
        threading.Thread(target=worker, args=(0, "task-root")),
        threading.Thread(target=worker, args=(1, "req-live")),
    ]
    for item in workers:
        item.start()
    assert all(item.wait(timeout=2) for item in ready)

    result = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())
    for item in workers:
        item.join(timeout=2)

    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}
    stopped_payload = json.loads(request_path.read_text(encoding="utf-8"))
    assert result.ok is True and result.request_id == "req-live"
    assert all(item.is_set() for item in observed)
    assert links["task-root"].status == "interrupted"
    assert stopped_payload["cancel_requested"] is True


def test_btw_expected_task_check_rejects_task_switch_race(tmp_path, monkeypatch) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread, _link = _bind_durable_task(agent, "task-old")
    append_guidance = agent.conversation_store.guidance.append

    def append_then_switch(request):
        entry = append_guidance(request)
        agent.conversation_store.tasks.bind(
            {
                "thread_id": thread.thread_id,
                "task_id": "task-new",
                "goal": "用户刚刚启动的新任务",
                "status": "active",
                "now": time.time() + 10,
            }
        )
        return entry

    monkeypatch.setattr(agent.conversation_store.guidance, 'append', append_then_switch)

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 只应用到我发送时看到的当前任务"),
        _scope(),
    )

    assert result.ok is False
    assert result.request_id == "task-old"
    assert "结束或切换" in result.message
    assert agent.conversation_store.guidance.pending("task", "task-old") == []
    assert agent.conversation_store.guidance.pending("task", "task-new") == []
    assert not any(
        item.reason == "user_guidance" for item in agent.conversation_store.wakes.pending()
    )


def test_status_uses_typed_facts_without_guidance_history(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_name="MiniMax-M2.7",
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    # 有 Home 时 /status 的模型名来自 owner 的 v6 目录（AgentConfig.model_name 不再生效），先选好同名目录模型。
    profile_id, _ = add_model_profile(agent, model_name="MiniMax-M2.7")
    execute_model_profile_operation(agent, "set_default", {"profile_id": profile_id})
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    chunk_path = gateway_chunk_path(paths, "req-1")
    chunk_path.write_text(
        '{"kind":"tool_progress","progress":{"tool":"run_command","phase":"finished","status":"localized","ok":true,"detail":"secret"}}\n',
        encoding="utf-8",
    )
    agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )

    result = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())

    assert result.ok is True
    assert "状态：运行中" in result.message
    assert "最近进展：刚完成一个执行步骤" in result.message
    assert "MiniMax-M2.7" in result.message
    assert "run_command" not in result.message
    assert "secret" not in result.message
    assert "引导" not in result.message


def test_status_follows_durable_task_after_initial_request_finished(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_name="MiniMax-M2.7",
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    paths = gateway_paths(agent)
    _bind_durable_task(agent, "req-background", goal="整理一周入职方案")
    agent.subagents.create_run(
        goal="整理每日安排",
        thought="先列清单",
        plan=["读取", "整理"],
        attributes={CONVERSATION_REQUEST_ID_ATTR: "req-background"},
    )

    result = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())

    assert result.ok is True
    assert result.request_id == "req-background"
    assert result.status is not None
    assert result.status.state == "running"
    assert result.status.task == "整理一周入职方案"
    assert result.status.subagent_total == 1
    assert result.status.subagent_running == 1
    assert "状态：运行中" in result.message
    assert "子代理 1" in result.message


def test_status_keeps_resumable_task_but_does_not_call_it_running_without_executor(
    tmp_path,
) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_name="MiniMax-M2.7",
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    paths = gateway_paths(agent)
    _bind_durable_task(agent, "req-resumable", goal="继续原来的代码任务")

    result = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())

    assert result.ok is True
    assert result.request_id == "req-resumable"
    assert result.status is not None
    assert result.status.state == "idle"
    assert result.status.task == "继续原来的代码任务"
    assert result.status.elapsed_seconds == 0
    assert result.status.recent_progress == ""
    assert "状态：空闲" in result.message
    assert "任务：继续原来的代码任务" in result.message


def test_completed_task_projection_with_live_claim_remains_controllable(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread, _link = _bind_durable_task(
        agent,
        "req-background",
        goal="继续同一个后台任务",
    )
    claim = agent.conversation_store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "req-background",
            "reason": "user_guidance",
            "lease_seconds": 300,
        }
    )
    assert claim is not None
    completed = agent.conversation_store.tasks.update_status(
        {
            "task_id": "req-background",
            "status": "completed",
            "expected_status": "active",
        }
    )
    assert completed is not None and completed.status == "completed"

    status = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())
    steered = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 按刚补充的要求继续"),
        _scope(),
    )
    stopped = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())

    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}
    assert status.request_id == "req-background"
    assert status.status is not None and status.status.state == "running"
    assert status.status.task == "继续同一个后台任务"
    assert steered.ok is True and steered.request_id == "req-background"
    assert [
        item.message for item in agent.conversation_store.guidance.pending("task", "req-background")
    ] == ["按刚补充的要求继续"]
    assert agent.conversation_store.wakes.pending() == []
    assert stopped.ok is True and stopped.request_id == "req-background"
    assert links["req-background"].status == "interrupted"


def test_expired_claim_does_not_revive_completed_task_projection(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread, _link = _bind_durable_task(agent, "req-expired")
    claim = agent.conversation_store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "req-expired",
            "reason": "user_guidance",
            "lease_seconds": 30,
            "now": time.time() - 3600,
        }
    )
    assert claim is not None
    completed = agent.conversation_store.tasks.update_status(
        {
            "task_id": "req-expired",
            "status": "completed",
            "expected_status": "active",
        }
    )
    assert completed is not None and completed.status == "completed"

    status = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())
    steered = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 不应进入过期任务"),
        _scope(),
    )

    assert status.request_id == ""
    assert status.status is not None and status.status.state == "idle"
    assert steered.ok is False
    assert agent.conversation_store.guidance.pending("task", "req-expired") == []


def test_control_candidates_read_one_execution_snapshot_per_thread(
    tmp_path,
    monkeypatch,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    thread, first = _bind_durable_task(agent, "req-first")
    _thread, second = _bind_durable_task(agent, "req-second")
    for link in (first, second):
        assert (
            agent.conversation_store.tasks.update_status(
                {
                    "task_id": link.task_id,
                    "status": "completed",
                    "expected_status": "active",
                }
            )
            is not None
        )
    assert (
        agent.conversation_store.claims.acquire(
            {
                "thread_id": thread.thread_id,
                "task_id": "req-second",
                "reason": "user_guidance",
                "lease_seconds": 300,
            }
        )
        is not None
    )

    calls = {"policies": 0, "claim": 0}
    original_policies = agent.conversation_store.progress.list_report
    original_claim = agent.conversation_store.claims.load_report

    def policies(*args, **kwargs):
        calls["policies"] += 1
        return original_policies(*args, **kwargs)

    def claim(*args, **kwargs):
        calls["claim"] += 1
        return original_claim(*args, **kwargs)

    monkeypatch.setattr(agent.conversation_store.progress, 'list_report', policies)
    monkeypatch.setattr(agent.conversation_store.claims, "load_report", claim)

    candidates = control_service._control_active_conversation_links(
        agent.conversation_store,
        thread.thread_id,
        agent.conversation_store.tasks.list(thread.thread_id),
    )

    assert [item.task_id for item in candidates] == ["req-second"]
    assert calls == {"policies": 1, "claim": 1}


def test_live_claim_does_not_revive_explicitly_interrupted_task(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread, _link = _bind_durable_task(agent, "req-stopped")
    claim = agent.conversation_store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "req-stopped",
            "reason": "user_guidance",
            "lease_seconds": 300,
        }
    )
    assert claim is not None
    interrupted = agent.conversation_store.tasks.update_status(
        {
            "task_id": "req-stopped",
            "status": "interrupted",
            "expected_status": "active",
        }
    )
    assert interrupted is not None and interrupted.status == "interrupted"

    status = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())
    steered = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/btw 不应进入已经停止的执行轮"),
        _scope(),
    )

    assert status.request_id == ""
    assert status.status is not None and status.status.state == "idle"
    assert steered.ok is False
    assert agent.conversation_store.guidance.pending("task", "req-stopped") == []


def test_status_reports_the_single_thread_compact_generation(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    _bind_durable_task(agent, "req-background")

    result = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())

    assert result.status is not None
    assert result.status.compact_generation == 0
    assert "压缩次数：0" in result.message
    assert "聊天上下文" not in result.message
    assert "任务上下文" not in result.message


def test_context_control_reads_the_same_thread_and_auto_compact_policy(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_name="test-model",
            model_context_window_tokens=20_000,
            # 与系统自身约定一致：max_tokens ≤ window//4（model_profiles 就是这么夹的）。
            # 不夹的话，压缩守卫会判“固定前缀+预留输出装不进 20k 窗口”而 fail-closed。
            max_tokens=4_096,
            memory_compact_trigger_percent=80,
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    # 有 Home 时模型名与窗口来自 owner 的 v6 目录（AgentConfig 的连接字段不再生效），先选好同参数的目录模型。
    profile_id, _ = add_model_profile(agent, model_name="test-model", model_context_window_tokens=20_000)
    execute_model_profile_operation(agent, "set_default", {"profile_id": profile_id})
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    agent.conversation_store.messages.append(
        {
            "thread_id": thread.thread_id,
            "role": "user",
            "content": "查看真实上下文占用",
            "channel": "feishu",
        }
    )

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/context"),
        _scope(),
    )
    unchanged = agent.conversation_store.threads.load(thread.thread_id)

    assert result.ok is True
    assert "模型：test-model" in result.message
    assert "20,000 tokens" in result.message
    assert "80%" in result.message
    assert "未压缩消息 1 条" in result.message
    assert unchanged is not None and unchanged.compact_generation == 0


def test_manual_compact_uses_canonical_checkpoint_lane_and_custom_instructions(tmp_path, monkeypatch) -> None:
    prompts: list[str] = []

    class SummaryBackend:
        name = "summary-test"

        def probe_tool_capability(self):
            return _native_test_capability(
                self.name, "local://manual-compact-test"
            )

        def generate(self, prompt: str, **_kwargs) -> ModelResponse:
            prompts.append(prompt)
            return ModelResponse(text="已保留的会话摘要", backend=self.name)

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_context_window_tokens=20_000,
            # 与系统自身约定一致：max_tokens ≤ window//4（model_profiles 就是这么夹的）。
            # 不夹的话，压缩守卫会判“固定前缀+预留输出装不进 20k 窗口”而 fail-closed。
            max_tokens=4_096,
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    agent.backend = SummaryBackend()
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    for role in ("user", "assistant"):
        agent.conversation_store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": role,
                "content": f"需要压缩的 {role} 消息 " + "详细对话历史。" * 2_500,
                "channel": "feishu",
            }
        )
    original_rows = agent.conversation_store.messages.recent(thread.thread_id, limit=0)
    monkeypatch.setattr(agent, "run", lambda *_args, **_kwargs: pytest.fail("手动压缩发送了业务请求"))

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/compact 优先保留未完成事项"),
        _scope(),
    )
    compacted = agent.conversation_store.threads.load(thread.thread_id)

    assert result.ok is True
    assert "Context compacted · generation 1" in result.message
    assert result.status is not None
    assert result.status.compact_generation == 1
    assert compacted is not None and compacted.compact_generation == 1
    assert compacted.compact_checkpoint_id
    assert "优先保留未完成事项" in prompts[0]
    assert "会话历史估算" in result.message
    assert agent.conversation_store.messages.recent(thread.thread_id, limit=0) == original_rows


def test_manual_compact_without_history_is_a_successful_noop(tmp_path) -> None:
    """空会话不调用模型、不推进代次，也不能冒充压缩失败。"""

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/compact"),
        _scope(),
    )

    assert result.ok is True
    assert result.status is None
    assert result.message == "当前会话还没有可压缩的历史。"
    assert agent.conversation_store.threads.list() == []


def test_manual_compact_after_task_head_uses_thread_source_and_replays_receipt(tmp_path, monkeypatch) -> None:
    from agent_py_agent.agent.conversation import compact as compact_module

    prompts: list[str] = []

    class SummaryBackend:
        name = "manual-thread-scope-test"

        def probe_tool_capability(self):
            return _native_test_capability(self.name, "local://manual-thread-scope-test")

        def generate(self, prompt: str, **_kwargs) -> ModelResponse:
            prompts.append(prompt)
            return ModelResponse(text="全线程已完成历史摘要", backend=self.name)

    agent = SimpleAgent(AgentConfig(
        model_backend="echo", model_context_window_tokens=20_000, max_tokens=4_096,
        gateway_per_user_owner_scoping=False,
    ), tmp_path)
    agent.backend = SummaryBackend()
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "u-1", "channel": "feishu",
        "channel_conversation_id": "c-1", "channel_user_id": "u-1",
    })
    rows = [store.messages.append({
        "thread_id": thread.thread_id, "role": role, "content": f"原始历史 {role} " + "详细对话历史。" * 2_500,
        "channel": "feishu", "metadata": {"conversation_request_id": f"prior-{role}"},
    }) for role in ("user", "assistant")]
    local_source = load_conversation_compact_source(
        agent, store, thread, scope=CompactScope(kind="task", task_id="task-A", created_at=1.0),
        selector_factory=lambda positions: lambda row: positions[row.message_id] == 0,
    )
    with monkeypatch.context() as local_patch:
        local_patch.setattr(compact_module, "_summarize", lambda *_args, **_kwargs: "仅任务A的摘要")
        local = prepare_conversation_context(
            agent, store, thread, options=ConversationCompactOptions(force=True, source=local_source),
        )
    assert local.compacted and local.thread.compact_generation == 1
    assert local.thread.summary == ""
    thread_source = load_conversation_compact_source(
        agent, store, local.thread, scope=THREAD_COMPACT_SCOPE,
    )
    # 手动压缩在该会话的模型作用域里估算（提示与工具视图随作用域投影），预期值须在同一作用域里算。
    with selected_model_scope(agent, thread_id=thread.thread_id):
        expected_before = compact_module._projected_context_tokens(
            agent, thread_source.compact_context.view.summary, list(thread_source.messages), "",
            operation_evidence=thread_source.compact_context.view.operation_evidence,
            recent_operation_evidence=thread_source.recent_operation_evidence,
        )
    monkeypatch.setattr(agent, "run", lambda *_args, **_kwargs: pytest.fail("手动压缩发送了业务请求"))
    paths = gateway_paths(agent)
    command = _command("/compact")
    scope = GatewayControlScope("u-1", "feishu", "c-1", metadata={"message_id": "manual-thread-1"})
    first = execute_gateway_control_operation(agent, paths, command, scope, command_text="/compact")
    replay = execute_gateway_control_operation(agent, paths, command, scope, command_text="/compact")

    assert first.state == replay.state == "completed"
    assert json.loads(json.dumps(gateway_control_operation_status_payload(first))) == (
        gateway_control_operation_status_payload(replay)
    )
    assert gateway_control_operation_status_payload(replay)["ok"] is True
    assert f"会话历史估算（不含下一请求）：{expected_before:,} →" in first.result["message"]
    assert "压缩前待处理历史 2 条已完成消息" in first.result["message"]
    assert len(prompts) == 1
    assert store.messages.recent(thread.thread_id, limit=0) == rows
    committed = store.threads.require(thread.thread_id)
    assert committed.compact_generation == 2
    checkpoints = committed_compact_checkpoint_chain(agent, committed)
    assert len(checkpoints) == 2
    assert checkpoints[0]["scope"]["kind"] == "task"
    assert checkpoints[1]["scope"] == THREAD_COMPACT_SCOPE.to_dict()
    assert checkpoints[1]["source_message_ids"] == [row.message_id for row in rows]
    again = execute_gateway_control_operation(
        agent, paths, command,
        GatewayControlScope("u-1", "feishu", "c-1", metadata={"message_id": "manual-thread-2"}),
        command_text="/compact",
    )
    assert again.state == "completed" and again.result["ok"] is True
    assert "没有新的已完成历史" in again.result["message"]
    assert len(prompts) == 1
    assert store.threads.require(thread.thread_id).compact_generation == 2


def test_manual_compact_rejects_a_live_turn_and_effort_never_fakes_an_effect(tmp_path) -> None:
    # /effort 现在是会话设置：档位会保存，但模型不支持调节时回执必须如实说明不改变请求。
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-live.json", _request("req-live"))

    compact = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/compact"),
        _scope(),
    )
    effort = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/effort high"),
        _scope(),
    )
    effort_status = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/effort"),
        _scope(),
    )

    assert compact.ok is False
    assert "仍在运行" in compact.message
    assert effort.ok is True
    assert "本会话智能程度：高（本会话设置）" in effort.message
    assert "不支持调节智能程度" in effort.message and "暂不改变请求" in effort.message
    assert effort_status.ok is True
    assert "高（本会话设置）" in effort_status.message and "不支持调节智能程度" in effort_status.message


def test_manual_compact_cas_race_does_not_replace_winning_head(tmp_path, monkeypatch) -> None:
    from agent_py_agent.agent.conversation import compact as compact_module

    agent = SimpleAgent(AgentConfig(
        model_backend="echo", model_context_window_tokens=20_000, max_tokens=4_096,
        gateway_per_user_owner_scoping=False,
    ), tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "u-1", "channel": "feishu",
        "channel_conversation_id": "c-1", "channel_user_id": "u-1",
    })
    rows = [store.messages.append({
        "thread_id": thread.thread_id, "role": role, "content": f"并发前历史 {role} " + "详细对话历史。" * 400,
        "channel": "feishu",
    }) for role in ("user", "assistant")]
    # 有 Home 时目录未选模型即未配置，手动压缩会先失败；显式注入的 echo 后端才在模型作用域里保留。
    agent.backend = get_backend("echo", agent.config)
    original_commit = compact_module._commit_compact_candidate
    monkeypatch.setattr(compact_module, "_summarize", lambda *_args, **_kwargs: "本次候选摘要")
    monkeypatch.setattr(agent, "run", lambda *_args, **_kwargs: pytest.fail("手动压缩发送了业务请求"))

    def concurrent_commit(request, candidate):
        store.threads.update_atomic(thread.thread_id, lambda current: replace(
            current, compact_generation=current.compact_generation + 1,
            summary="并发提交者的摘要",
        ))
        return original_commit(request, candidate)

    monkeypatch.setattr(compact_module, "_commit_compact_candidate", concurrent_commit)
    result = execute_gateway_conversation_control(
        agent, gateway_paths(agent), _command("/compact"), _scope(),
    )
    winner = store.threads.require(thread.thread_id)
    assert result.ok is False
    assert winner.compact_generation == 1
    assert winner.summary == "并发提交者的摘要"
    assert store.messages.recent(thread.thread_id, limit=0) == rows


def test_manual_compact_stop_interrupts_provider_and_preserves_generation(tmp_path) -> None:
    entered = threading.Event()
    fixture_cleanup = threading.Event()
    results: list[object] = []

    class BlockingSummaryBackend:
        name = "blocking-summary-test"

        def probe_tool_capability(self):
            return _native_test_capability(
                self.name, "local://manual-compact-stop-test"
            )

        def generate(self, _prompt: str, **_kwargs) -> ModelResponse:
            entered.set()
            while not is_interrupted() and not fixture_cleanup.wait(0.01):
                pass
            raise InterruptedError("provider connection closed by exact compact stop")

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            model_context_window_tokens=20_000,
            # 与系统自身约定一致：max_tokens ≤ window//4（model_profiles 就是这么夹的）。
            # 不夹的话，压缩守卫会判“固定前缀+预留输出装不进 20k 窗口”而 fail-closed。
            max_tokens=4_096,
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    agent.backend = BlockingSummaryBackend()
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    for role in ("user", "assistant"):
        agent.conversation_store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": role,
                "content": f"中断前必须保留的 {role} 历史",
                "channel": "feishu",
            }
        )
    compact_scope = GatewayControlScope(
        "u-1",
        "feishu",
        "c-1",
        metadata={"message_id": "compact-control-1"},
    )
    # 在工作线程的计时前完成真实 owner 初始化，压缩和停止仍走原控制入口。
    compact_status = execute_gateway_conversation_control(
        agent, paths, _command("/compact status"), compact_scope,
    )
    assert compact_status.ok is True

    worker = threading.Thread(
        target=lambda: results.append(
            execute_gateway_conversation_control(
                agent,
                paths,
                _command("/compact"),
                compact_scope,
            )
        )
    )
    worker.start()
    try:
        assert entered.wait(timeout=2)

        stop = execute_gateway_conversation_control(
            agent,
            paths,
            _command("/stop"),
            GatewayControlScope(
                "u-1",
                "feishu",
                "c-1",
                metadata={
                    "message_id": "compact-stop-1",
                    "target_control_message_id": "compact-control-1",
                },
            ),
        )
        worker.join(timeout=2)

        assert stop.ok is True
        assert stop.delivery_status == "accepted"
        assert not worker.is_alive()
        assert len(results) == 1
        compact_result = results[0]
        assert compact_result.ok is False
        assert compact_result.error_code == "COMPACT_INTERRUPTED"
        unchanged = agent.conversation_store.threads.load(thread.thread_id)
        assert unchanged is not None
        assert unchanged.compact_generation == 0
        assert unchanged.compact_checkpoint_id == ""
        assert unchanged.compact_consecutive_failures == 0
        assert len(agent.conversation_store.messages.recent(thread.thread_id, limit=10)) == 2
    finally:
        fixture_cleanup.set()
        worker.join(timeout=2)


def test_stop_persists_and_signals_only_matching_request(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-1.json"
    write_json_file(request_path, _request("req-1"))
    _bind_live_main_request(agent, request_path)
    ready = threading.Event()
    observed = threading.Event()

    def worker() -> None:
        with register_interruptible("conversation-request:req-1"):
            ready.set()
            while not is_interrupted():
                time.sleep(0.01)
            observed.set()

    thread = threading.Thread(target=worker)
    thread.start()
    assert ready.wait(timeout=2)

    result = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())
    thread.join(timeout=2)

    assert result.ok is True
    assert observed.is_set()
    payload = request_path.read_text(encoding="utf-8")
    assert '"cancel_requested": true' in payload
    assert '"control_status": "stopping"' in payload


def test_stop_expected_turn_never_switches_to_newer_live_request(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-new.json"
    write_json_file(request_path, _request("req-new"))
    scope = GatewayControlScope(
        "u-1",
        "feishu",
        "c-1",
        metadata={
            "message_id": "stop-old-window",
            "expected_turn_id": "req-old",
        },
    )

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/stop"),
        scope,
    )

    assert result.ok is False
    assert result.delivery_status == "rejected"
    assert result.request_id == "req-old"
    payload = json.loads(request_path.read_text(encoding="utf-8"))
    assert payload.get("cancel_requested") is not True
    assert payload.get("turn_phase", "open") == "open"


# LLM: 异常路径也必须清理自己的worker/transport；真实停止事实与耗时在cleanup前固定，不能清理制造通过。
# 函数用途: 验证原停止回执不会等待慢关闭，并让失败样本也能正常结束测试进程。
def test_stop_ack_is_bounded_when_provider_transport_close_blocks(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-slow-close.json"
    write_json_file(request_path, _request("req-slow-close"))
    _bind_live_main_request(agent, request_path)
    ready = threading.Event()
    release_cleanup = threading.Event()
    cleanup_started = threading.Event()
    cleanup_finished = threading.Event()
    observed = threading.Event()
    fixture_cleanup = threading.Event()

    def blocking_close() -> None:
        cleanup_started.set()
        release_cleanup.wait(timeout=3.0)
        cleanup_finished.set()

    def worker() -> None:
        with register_interruptible("conversation-request:req-slow-close"):
            with register_interrupt_callback(blocking_close):
                ready.set()
                while not is_interrupted() and not fixture_cleanup.wait(0.01):
                    pass
            if is_interrupted():
                observed.set()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert ready.wait(timeout=2)

        started = time.monotonic()
        result = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())
        elapsed = time.monotonic() - started

        assert cleanup_started.wait(timeout=1.0)
        # 在释放关闭回调前核对 ACK；不能由 finally 的清理动作制造通过。
        assert not cleanup_finished.is_set()
        stop_observed = observed.wait(timeout=2)
    finally:
        fixture_cleanup.set()
        release_cleanup.set()
        thread.join(timeout=2)
        if cleanup_started.is_set():
            assert cleanup_finished.wait(timeout=2)

    assert result.ok is True
    assert elapsed < 1.2
    assert stop_observed
    assert not thread.is_alive()


@pytest.mark.parametrize("matching_marker", [True, False])
def test_golden_process_marker_resolves_only_owned_descendant_pid(tmp_path, matching_marker):
    """沙箱内 PID 可与宿主无关进程重号；非主线程派生的真实执行体仍须可核验。"""
    from agent_py_agent.tests.golden.replayer import _linux_marker_host_pid

    marker = tmp_path / "owner" / "process-ready"
    proc = tmp_path / "proc"
    for pid, namespace_pid, command in (
        (100, 100, b"gateway"),
        (102, 3, os.fsencode(marker if matching_marker else tmp_path / "other-marker")),
        (3, 3, os.fsencode(marker)),
    ):
        process = proc / str(pid)
        process.mkdir(parents=True)
        (process / "status").write_text(f"NSpid:\t{pid}\t{namespace_pid}\n")
        (process / "cmdline").write_bytes(command)
    # 线程 101 才是 Popen 的父任务，进程 3 虽同号、同命令也不属于本 Gateway。
    task = proc / "100" / "task" / "101"
    task.mkdir(parents=True)
    (task / "children").write_text("102")

    host_pid = _linux_marker_host_pid(100, 3, marker, proc_root=proc)

    assert host_pid == (102 if matching_marker else None)


def test_stop_interrupts_active_ordinary_task_after_foreground_yield(tmp_path) -> None:
    """前台请求已结束、没有 claim/进程时，thread 的 active root 仍必须可被 /stop。"""
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread, _link = _bind_durable_task(agent, "req-waiting-children")
    agent.conversation_store.tasks.select_workspace_task(
        {"thread_id": thread.thread_id, "task_id": "req-waiting-children"}
    )

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/stop"),
        _scope(),
    )

    stopped = agent.conversation_store.tasks.load("req-waiting-children")
    assert result.ok is True and result.request_id == "req-waiting-children"
    assert stopped is not None and stopped.status == "interrupted"


def test_stop_interrupts_durable_task_and_cancels_only_current_children(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    thread, _link = _bind_durable_task(agent, "req-background")
    child = agent.subagents.create_run(
        goal="整理子目录",
        thought="先检查",
        plan=["读取", "整理"],
        attributes={CONVERSATION_REQUEST_ID_ATTR: "req-background"},
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": child.id,
            "goal": child.goal,
            "status": "active",
        }
    )
    agent.local_store.task_registry.register_task(
        "req-background",
        status="running",
        goal="整理持久后台资料",
    )
    ready = threading.Event()
    observed = threading.Event()

    def worker() -> None:
        with register_interruptible("conversation-request:req-background"):
            ready.set()
            while not is_interrupted():
                time.sleep(0.01)
            observed.set()

    thread_worker = threading.Thread(target=worker)
    thread_worker.start()
    assert ready.wait(timeout=2)

    result = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())
    thread_worker.join(timeout=2)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and agent.subagents.load(child.id).status != "CANCELLED":
        time.sleep(0.01)

    links = {item.task_id: item for item in agent.conversation_store.tasks.list(thread.thread_id)}
    assert result.ok is True
    assert result.request_id == "req-background"
    assert observed.is_set()
    assert links["req-background"].status == "interrupted"
    assert links[child.id].status == "cancelled"
    assert agent.subagents.load(child.id).status == "CANCELLED"
    assert agent.local_store.task_registry.lookup_task("req-background")["status"] == "interrupted"
    deliver, reason = _background_delivery_decision(
        agent,
        BackgroundRunRequest(thread_id=thread.thread_id, task_id="req-background"),
    )
    assert deliver is False
    assert reason == "task_interrupted"


def test_status_and_stop_follow_typed_request_lineage_to_subagents(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    _bind_live_main_request(agent, paths.processing / "req-1.json")
    child = agent.subagents.create_run(
        goal="整理子目录",
        thought="先检查",
        plan=["读取", "整理"],
        attributes={CONVERSATION_REQUEST_ID_ATTR: "req-1"},
    )

    status = execute_gateway_conversation_control(agent, paths, _command("/status"), _scope())
    stopped = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and agent.subagents.load(child.id).status != "CANCELLED":
        time.sleep(0.01)

    assert status.status is not None
    assert status.status.subagent_total == 1
    assert status.status.subagent_running == 1
    assert stopped.ok is True
    assert agent.subagents.load(child.id).status == "CANCELLED"


def test_stop_waits_for_inflight_creation_before_freezing_children(tmp_path, monkeypatch) -> None:
    from contextlib import contextmanager

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-late-child.json", _request("req-late-child"))
    _bind_live_main_request(agent, paths.processing / "req-late-child.json")
    original_guard = agent.subagents.creation_guard
    waiting = threading.Event()
    results, errors = [], []

    @contextmanager
    def observed_guard():
        if threading.current_thread() is stopper:
            waiting.set()
        with original_guard():
            yield

    def stop():
        try:
            results.append(execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope()))
        except Exception as exc:
            errors.append(exc)

    stopper = threading.Thread(target=stop, daemon=True)
    monkeypatch.setattr(agent.subagents, "creation_guard", observed_guard)
    with agent.subagents.creation_guard():
        stopper.start()
        assert waiting.wait(2), "停止线程必须到达原创建锁"
        assert not results
        child = agent.subagents.create_run(
            goal="模拟已进入 handler 的迟到派工",
            thought="停止线程必须等创建事务退出后固定谱系",
            plan=["落盘", "等待停止侧收口"],
            attributes={CONVERSATION_REQUEST_ID_ATTR: "req-late-child"},
        )

    stopper.join(3)
    assert not stopper.is_alive() and not errors
    assert results[0].ok is True
    assert agent.subagents.load(child.id).status == "CANCELLED"


def test_stop_does_not_recreate_request_that_finished_during_control(tmp_path, monkeypatch) -> None:
    from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic as real_update

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-finished.json"
    write_json_file(request_path, _request("req-finished"))

    def finish_then_update(path, updater, **kwargs):
        path.unlink()
        return real_update(path, updater, **kwargs)

    monkeypatch.setattr(
        "agent_py_agent.agent.gateway_parts.control_service.update_json_file_atomic",
        finish_then_update,
    )

    result = execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())

    assert result.ok is False
    assert "刚刚结束" in result.message
    assert not request_path.exists()


def test_interrupted_request_finishes_without_model_execution(tmp_path, monkeypatch) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-cancelled.json"
    payload = _request("req-cancelled")
    payload["cancel_requested"] = True
    write_json_file(request_path, payload)
    monkeypatch.setattr(
        agent,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not run")),
    )

    response = _handle_gateway_request(agent, request_path)

    assert response["ok"] is True
    assert response["status"] == "interrupted"
    assert response["error_code"] == "INTERRUPTED"
    assert response["response"] == ""
    assert response["channel_delivery"]["projection_status"] == "suppressed_user_stop"


def test_interrupted_result_never_becomes_assistant_transcript(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    context = GatewayAskRunContext(
        agent=agent,
        request=_request("req-stop"),
        request_path=tmp_path / "req-stop.json",
        response_path=tmp_path / "req-stop.response.json",
        request_id="req-stop",
        on_chunk=None,
    )
    result = ModelResponse(
        text="",
        backend="test",
        runtime_status="cancelled",
        runtime_reason="user_stop",
        runtime_source="conversation_control",
    )

    persisted = persist_gateway_assistant_result(
        context,
        GatewayConversationContext(thread_id=thread.thread_id),
        result,
    )

    assert persisted.channel_delivery["projection_status"] == "suppressed_user_stop"
    assert agent.conversation_store.messages.recent(thread.thread_id, limit=10) == []


def test_persisted_assistant_keeps_public_body_and_stores_terminal_tool_fold(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    request = _request("req-terminal-fold")
    context = GatewayAskRunContext(
        agent=agent,
        request=request,
        request_path=tmp_path / "req-terminal-fold.json",
        response_path=tmp_path / "req-terminal-fold.response.json",
        request_id="req-terminal-fold",
        on_chunk=None,
    )
    result = SimpleNamespace(
        response="已经完成检查。",
        archive_tool_calls=[
            {
                "tool": "read_file",
                "ok": True,
                "scoped_call_id": "call-terminal-read",
                "model_summary": "读取配置并完成核对",
            }
        ],
        delivery_artifacts=[],
        operation_verification=None,
    )

    persisted = persist_gateway_assistant_result(
        context,
        GatewayConversationContext(thread_id=thread.thread_id),
        result,
    )
    rows = agent.conversation_store.messages.recent(thread.thread_id, limit=10)
    updated = agent.conversation_store.threads.load(thread.thread_id)

    assert persisted.channel_delivery["content"] == "已经完成检查。"
    assert len(rows) == 1
    assert rows[0].content == "已经完成检查。"
    assert rows[0].metadata["terminal_tool_fold"]["tool_call_count"] == 1
    assert "call-terminal-read" in rows[0].metadata["terminal_tool_fold"]["text"]
    assert updated is not None and updated.compact_generation == 0


def test_control_fails_closed_for_other_user(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-2.json", _request("req-2", user="u-2"))

    result = execute_gateway_conversation_control(
        agent, paths, _command("/stop"), _scope(user="u-1")
    )

    assert result.ok is False
    assert result.request_id == ""


# LLM: 正例HTTP也须使用真实Gateway启动产生的原G1临时凭据；不绕middleware、不伪造用户角色或更改payload。
# 函数用途: 从测试宿主的准确数据根读取原认证头，让原控制断言继续经过实际HTTP权限门。
def _http_host_headers(agent) -> dict[str, str]:
    return GatewayClientCredentials(agent.home_paths.root).headers()


def test_http_control_endpoint_returns_immediate_conversation_status(tmp_path, monkeypatch) -> None:
    from agent_py_agent.agent.gateway_parts import conversation_status_view as status_view

    release = threading.Event()
    build = status_view.build_gateway_status_snapshot

    def blocked_build(*args):
        assert release.wait(5)
        return build(*args)

    monkeypatch.setattr(status_view, "build_gateway_status_snapshot", blocked_build)
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    port = _free_port()
    server = GatewayHTTPServer(
        port,
        paths,
        params=GatewayHTTPServerParams(agent=agent),
    )
    server.start()
    try:
        body = json.dumps(
            {
                "command": "/status",
                "user_id": "u-1",
                "channel": "feishu",
                "conversation_id": "c-1",
                "metadata": {"message_id": "control-status-1"},
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/control",
            data=body,
            headers={"Content-Type": "application/json", **_http_host_headers(agent),
                     "X-User-Id": "u-1", "X-Channel": "feishu"},
        )
        def observe():
            with urllib.request.urlopen(request, timeout=5) as response:
                assert response.status == 200
                return json.loads(response.read().decode("utf-8"))

        before = {str(path) for path in paths.root.rglob("*")}
        initial = observe()
        assert initial["kind"] == "status"
        assert initial["ok"] is False
        assert initial["read_view"]["state"] == "initializing"
        assert initial["read_view"]["coverage"] == "unknown"
        assert "operation_id" not in initial
        release.set()
        deadline = time.monotonic() + 5
        while True:
            payload = observe()
            if payload["ok"]:
                break
            assert time.monotonic() < deadline, payload
            time.sleep(0.02)
        assert payload["kind"] == "status"
        assert payload["request_id"] == "req-1"
        assert "状态：运行中" in payload["message"]
        assert payload["task_status"]["permission_mode"]
        assert observe()["request_id"] == "req-1"
        assert {str(path) for path in paths.root.rglob("*")} == before
    finally:
        release.set()
        server.stop()



def test_http_ask_routes_verbose_before_active_turn_guidance(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True))
    port = _free_port()
    server = GatewayHTTPServer(
        port,
        paths,
        params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth),
    )
    server.start()
    try:
        body = json.dumps(
            {
                "kind": "ask",
                "goal": "/verbose on",
                "conversation_id": "c-1",
                "metadata": {"message_id": "control-verbose-1"},
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/ask",
            data=body,
            headers={
                "Content-Type": "application/json",
                **_http_host_headers(agent),
                "X-User-Id": "u-1",
                "X-Channel": "feishu",
            },
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
    finally:
        server.stop()

    thread = agent.conversation_store.threads.resolve(
        channel="feishu",
        channel_conversation_id="c-1",
        channel_user_id="u-1",
    )
    assert payload["status"] == "control"
    assert payload["kind"] == "verbose"
    assert payload["ok"] is True
    assert thread is not None and thread.verbose_level == "on"
    assert agent.conversation_store.messages.recent(thread.thread_id, limit=10) == []
    assert agent.conversation_store.guidance.pending("request", "req-1") == []
    assert list(paths.inbox.glob("*.json")) == []


# 函数用途: 用同一个原账准备正例与故障子进程的活动回合，不启动 worker 或 HTTP 服务。
def _prepare_http_live_window_stop(tmp_path):
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-1.json"
    write_json_file(request_path, _request("req-1"))
    _hold_foreground_lane(agent, request_path)
    _bind_live_main_request(agent, request_path)
    # 已晋升的 live 回合应由前台执行目标处理，不能先被排队取消路径认领。
    _thread, link = _bind_durable_task(agent, "req-1")
    assert GatewayTaskBindingWriter(request_path, "req-1")(link)
    agent.conversation_store.guidance.append(
        {
            "target_type": "request",
            "target_id": "req-1",
            "message": "尚未消费的旧引导",
            "sender": "feishu:u-1",
            "delivery": "current_request",
        }
    )
    return agent, paths, request_path


def test_http_ask_routes_stop_to_live_window_interrupt(tmp_path) -> None:
    _exercise_http_live_window_stop(*_prepare_http_live_window_stop(tmp_path))


# LLM: 业务停止证据在 fixture cleanup 前固定；故障子进程的行为预算仍覆盖活 worker、原注入和所有收尾。
# 函数用途: 在已准备的真实前台回合执行 HTTP 停止，并收尾本测试拥有的服务和线程。
def _exercise_http_live_window_stop(agent, paths, request_path) -> None:
    ready = threading.Event()
    stopped = threading.Event()
    fixture_cleanup = threading.Event()

    def worker() -> None:
        with register_interruptible("conversation-request:req-1"):
            ready.set()
            while not is_interrupted() and not fixture_cleanup.wait(0.01):
                pass
            if is_interrupted():
                stopped.set()

    thread = threading.Thread(target=worker)
    thread.start()
    server = None
    try:
        assert ready.wait(timeout=2)
        auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True))
        port = _free_port()
        server = GatewayHTTPServer(
            port,
            paths,
            params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth),
        )
        server.start()
        body = json.dumps(
            {
                "kind": "ask",
                "goal": "/stop",
                "conversation_id": "c-1",
                "metadata": {
                    "message_id": "control-stop-1",
                    "expected_turn_id": "req-1",
                },
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/ask",
            data=body,
            headers={
                "Content-Type": "application/json",
                **_http_host_headers(agent),
                "X-User-Id": "u-1",
                "X-Channel": "feishu",
            },
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        stop_observed = stopped.wait(timeout=2)
    finally:
        fixture_cleanup.set()
        try:
            if server is not None:
                server.stop()
        finally:
            thread.join(timeout=2)

    current = json.loads(request_path.read_text(encoding="utf-8"))
    assert payload["status"] == "control"
    assert payload["kind"] == "stop"
    assert payload["request_id"] == "req-1"
    assert stop_observed
    assert not thread.is_alive()
    assert current["cancel_requested"] is True
    assert agent.conversation_store.guidance.pending("request", "req-1") == []


# LLM: 临时HTTP夹具带原G1凭据，路径/用户身份和payload与原用例相同；finally 停止夹具，不能作为生产 Gateway 验收。
# 函数用途: 发一次插件控制请求并读回真实 HTTP 回执，拆平测试函数而不删掉中断、引导或原请求断言。
def _http_plugin_control_payload(server, endpoint, command) -> dict:
    server.start()
    try:
        body = json.dumps({
            "kind": "ask", "goal": command, "command": command, "conversation_id": "c-1",
            "metadata": {"message_id": "command-1", "expected_turn_id": "req-1"},
        }).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/{endpoint}", data=body,
            headers={"Content-Type": "application/json", "X-User-Id": "u-1", "X-Channel": "feishu",
                     **_http_host_headers(server.agent)},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))
    finally:
        server.stop()


@pytest.mark.parametrize("endpoint", ["ask", "control"])
# C10（2026-10-01）起 IM 回执与 TUI 只共用 ok/message/error_code，细分 reason 只留在 TUI 目录回执里。
# 本用例关闭按用户分 owner，IM 请求就在本机 local/main 上跑，按 /settings 同一规则算管理员；
# 所以安装缺失文件走到安装工具的参数拒绝。普通用户被拒由 test_plugins_chat_control.py 覆盖。
@pytest.mark.parametrize("case", [
    ("/not-a-command anything", "unsupported", False, None),
    ("/plugins", "plugins", True, None),
    ("/plugins help install", "plugins", True, None),
    ("/plugins@", "plugins", False, "INVALID_COMMAND_ARGUMENTS"),
    ("/PLUGINS@Demo run", "plugins", False, "UNKNOWN_PLUGIN"),
    ('/plugins@demo run --path "C:\\new folder\\中文.txt" -- -x | literal', "plugins", False, "UNKNOWN_PLUGIN"),
    ('/plugins install "中文 a.whl"', "plugins", False, "TOOL_INVALID_ARGUMENTS"),
    ("/plugins install", "plugins", False, "INVALID_COMMAND_ARGUMENTS"),
    ('/plugins install "未闭合', "plugins", False, "INVALID_COMMAND_ARGUMENTS"),
])
def test_http_plugin_help_and_errors_do_not_call_model_guidance_or_stop(tmp_path, monkeypatch, endpoint, case) -> None:
    from agent_py_agent.agent.gateway_parts import http_handlers

    command, kind, ok, error_code = case
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    request_path = paths.processing / "req-1.json"
    write_json_file(request_path, _request("req-1"))
    before = request_path.read_bytes()
    agent.conversation_store.guidance.append({
        "target_type": "request", "target_id": "req-1", "message": "原任务的补充",
        "sender": "feishu:u-1", "delivery": "current_request",
    })
    guidance_before = agent.conversation_store.guidance.pending("request", "req-1")
    control = MagicMock(wraps=http_handlers._handle_persistent_control_operation)
    monkeypatch.setattr(http_handlers, "_handle_persistent_control_operation", control)
    model = MagicMock(side_effect=AssertionError("命令错误不能调用模型"))
    monkeypatch.setattr(agent, "run", model)
    interrupted = threading.Event()
    auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True))
    port = _free_port()
    server = GatewayHTTPServer(
        port,
        paths,
        params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth),
    )
    with register_interruptible("conversation-request:req-1"), register_interrupt_callback(interrupted.set):
        payload = _http_plugin_control_payload(server, endpoint, command)
        assert not is_interrupted()

    if endpoint == "ask":
        assert payload["status"] == "control"
    assert payload["kind"] == kind
    assert payload["ok"] is ok
    assert payload.get("error_code") == error_code
    assert agent.conversation_store.guidance.pending("request", "req-1") == guidance_before
    assert list(paths.inbox.glob("*.json")) == []
    assert request_path.read_bytes() == before
    assert not interrupted.is_set()
    # C10（2026-10-01）起 IM 的 /plugins 走持久控制回执（同一消息重送不重复执行），不再在 /ask、/control 里提前短路；
    # 非插件的未知命令仍不进持久控制。
    assert control.called is (kind == "plugins")
    model.assert_not_called()


def test_http_audit_start_executes_control_instead_of_queueing_or_steering(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    paths.inbox.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True))
    port = _free_port()
    server = GatewayHTTPServer(
        port,
        paths,
        params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth),
    )
    server.start()
    try:
        body = json.dumps(
            {
                "kind": "ask",
                "goal": "/audit 30d 安全巡检 逐条核对这些来源",
                "conversation_id": "c-1",
                "metadata": {"message_id": "control-audit-1"},
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/ask",
            data=body,
            headers={
                "Content-Type": "application/json",
                **_http_host_headers(agent),
                "X-User-Id": "u-1",
                "X-Channel": "feishu",
            },
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
    finally:
        server.stop()

    assert payload["status"] == "control"
    assert payload["disposition"] == "system_command"
    assert payload["kind"] == "audit"
    assert payload["ok"] is True
    assert "Audit“安全巡检”已启动" in payload["message"]
    assert list(paths.inbox.glob("*.json")) == []
    assert agent.conversation_store.guidance.pending("request", "req-1") == []


def test_http_ask_steers_active_turn_without_creating_a_second_request(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    paths.processing.mkdir(parents=True, exist_ok=True)
    write_json_file(paths.processing / "req-1.json", _request("req-1"))
    _hold_foreground_lane(agent, paths.processing / "req-1.json")
    auth = AuthMiddleware(AuthManager(admin_user_id="admin", auth_enabled=True))
    port = _free_port()
    server = GatewayHTTPServer(
        port,
        paths,
        params=GatewayHTTPServerParams(agent=agent, auth_middleware=auth),
    )
    server.start()
    try:
        body = json.dumps(
            {
                "kind": "ask",
                "goal": "先简单回答我这句，原任务继续",
                "conversation_id": "c-1",
                "metadata": {"message_id": "om-live-chat"},
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/ask",
            data=body,
            headers={
                "Content-Type": "application/json",
                **_http_host_headers(agent),
                "X-User-Id": "u-1",
                "X-Channel": "feishu",
            },
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
    finally:
        server.stop()

    assert str(payload["request_id"]).startswith("gwreq-msg-")
    assert payload["target_turn_id"] == "req-1"
    assert payload["status"] == "delivery_unknown"
    assert payload["disposition"] == "active_turn_input"
    assert payload["delivery_status"] == "unknown"
    assert payload["input_state"] == "active_pending"
    assert list(paths.inbox.glob("*.json")) == []
    pending = agent.conversation_store.guidance.pending("request", "req-1")
    assert [item.message for item in pending] == ["先简单回答我这句，原任务继续"]
    assert pending[0].metadata["channel_message_id"] == "om-live-chat"


def test_promote_resumes_exact_active_sticky_task_without_shadow_link(tmp_path) -> None:
    """问题5 影子任务:每轮 /ask 派生新请求 id,精确 id 无 active link 时,
    回落线程持久化 workspace_task_id 续接原任务身份+原目录,不另建新 link。"""
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    task_dir = tmp_path / "tasks" / "req-first"
    task_dir.mkdir(parents=True, exist_ok=True)
    thread, _link = _bind_durable_task(agent, "req-first", task_path=str(task_dir))
    agent.conversation_store.tasks.select_workspace_task(
        {"thread_id": thread.thread_id, "task_id": "req-first"}
    )
    attrs = {
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": "req-second",
        "conversation_workspace_task_id": "req-first",
    }
    agent._current_run_params = RunParams(
        request_id="req-second",
        run_id="req-second",
        task_id="req-second",
        source="gateway",
        root_user_prompt="继续完成复刻任务",
        task_attributes=attrs,
    )
    try:
        from agent_py_agent.agent.conversation.task_promotion import (
            promote_current_conversation_task,
        )

        promoted = promote_current_conversation_task(agent)
    finally:
        del agent._current_run_params

    assert promoted is not None
    assert promoted.task_id == "req-first"  # 续接原任务身份,不派生新 id
    assert attrs["conversation_task_id"] == "req-first"
    assert promoted.task_path == str(task_dir)  # 同目录
    links = agent.conversation_store.tasks.list(thread.thread_id)
    assert [item.task_id for item in links] == ["req-first"]  # 无影子新 link
    assert str(links[0].status).strip().lower() == "active"


def test_promote_completed_sticky_task_starts_new_execution_in_new_workspace(tmp_path) -> None:
    """终态 sticky 仅供展示；没有精确选择的新消息建立自己的任务目录。"""
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    task_dir = tmp_path / "tasks" / "req-first"
    task_dir.mkdir(parents=True, exist_ok=True)
    thread, _link = _bind_durable_task(agent, "req-first", task_path=str(task_dir))
    agent.conversation_store.tasks.update_status(
        {"task_id": "req-first", "status": "completed", "expected_status": "active"}
    )
    agent.conversation_store.tasks.select_workspace_task(
        {"thread_id": thread.thread_id, "task_id": "req-first"}
    )
    attrs = {
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": "req-second",
    }
    agent._current_run_params = RunParams(
        request_id="req-second",
        run_id="req-second",
        task_id="req-second",
        source="gateway",
        root_user_prompt="继续把复刻任务做完",
        task_attributes=attrs,
    )
    try:
        from agent_py_agent.agent.conversation.task_promotion import (
            promote_current_conversation_task,
        )

        promoted = promote_current_conversation_task(agent)
    finally:
        del agent._current_run_params

    assert promoted is not None
    assert promoted.task_id == "req-second"  # 新执行代数
    assert Path(promoted.task_path) != task_dir.resolve()
    assert "conversation_continued_from_task_id" not in attrs
    links = agent.conversation_store.tasks.list(thread.thread_id)
    by_id = {item.task_id: item for item in links}
    assert str(by_id["req-first"].status).strip().lower() == "completed"  # 原任务保持终态
    assert str(by_id["req-second"].status).strip().lower() == "active"


def test_promote_without_sticky_link_still_binds_fresh_task(tmp_path) -> None:
    """无 sticky 目录(全新会话首轮):保持原行为,新建任务 link。"""
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
            "now": time.time() - 40,
        }
    )
    attrs = {
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": "req-new",
    }
    agent._current_run_params = RunParams(
        request_id="req-new",
        run_id="req-new",
        task_id="req-new",
        source="gateway",
        root_user_prompt="整理今天的资料",
        task_attributes=attrs,
    )
    try:
        from agent_py_agent.agent.conversation.task_promotion import (
            promote_current_conversation_task,
        )

        promoted = promote_current_conversation_task(agent)
    finally:
        del agent._current_run_params

    assert promoted is not None
    assert promoted.task_id == "req-new"
    assert attrs["conversation_task_id"] == "req-new"


def test_promote_blocked_by_running_policy_does_not_create_shadow_link(tmp_path) -> None:
    """旧任务仍被 progress policy 驱动执行中:promote 不建影子 link,
    由 workspace execution blocker 拦截本轮工作步骤。"""
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    task_dir = tmp_path / "tasks" / "req-first"
    task_dir.mkdir(parents=True, exist_ok=True)
    thread, _link = _bind_durable_task(agent, "req-first", task_path=str(task_dir))
    agent.conversation_store.tasks.select_workspace_task(
        {"thread_id": thread.thread_id, "task_id": "req-first"}
    )
    agent.conversation_store.progress.create(
        {
            "thread_id": thread.thread_id,
            "task_id": "req-first",
            "interval_seconds": 60,
            "now": time.time() - 30,
        }
    )
    attrs = {
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": "req-second",
        "conversation_workspace_task_id": "req-first",
    }
    agent._current_run_params = RunParams(
        request_id="req-second",
        run_id="req-second",
        task_id="req-second",
        source="gateway",
        root_user_prompt="继续完成复刻任务",
        task_attributes=attrs,
    )
    try:
        from agent_py_agent.agent.conversation.task_promotion import (
            promote_current_conversation_task,
        )

        promoted = promote_current_conversation_task(agent)
    finally:
        del agent._current_run_params

    assert promoted is None
    links = agent.conversation_store.tasks.list(thread.thread_id)
    assert [item.task_id for item in links] == ["req-first"]  # 无影子 link


def test_http_ask_prepared_fallback_preserves_all_execution_options() -> None:
    from agent_py_agent.agent.gateway_parts.http_handlers import (
        _AskRequestContext,
        _build_ask_request,
        _http_idempotent_request_identity,
    )

    body = {
        "metadata": {"message_id": "msg-options"},
        "conversation_id": "session-options",
        "inject": ["遵守规范"],
        "prompt_files": ["spec.md"],
        "save": False,
        "include_prompt": True,
        "resume_context": True,
        "client_capabilities": {
            "tool_approval": True,
            "rich_transcript": True,
        },
    }
    request_id, digest = _http_idempotent_request_identity(
        body,
        goal="继续完成",
        user_id="local-agent",
        channel="chat",
    )
    routed = dict(body)
    routed["metadata"] = {
        **body["metadata"],
        "client_input_digest": digest,
        "gateway_input_request_id": request_id,
    }

    prepared = _build_ask_request(
        _AskRequestContext(routed, "继续完成", request_id, "local-agent", "chat")
    )

    assert prepared["inject"] == ["遵守规范"]
    assert prepared["prompt_files"] == ["spec.md"]
    assert prepared["save"] is False
    assert prepared["include_prompt"] is True
    assert prepared["resume_context"] is True
    assert prepared["client_capabilities"] == {
        "tool_approval": True,
        "rich_transcript": True,
    }
    changed = dict(body)
    changed["save"] = True
    _same_request_id, changed_digest = _http_idempotent_request_identity(
        changed,
        goal="继续完成",
        user_id="local-agent",
        channel="chat",
    )
    assert changed_digest != digest


def test_input_lifecycle_ignores_orphan_terminal_projections(tmp_path) -> None:
    from agent_py_agent.agent.gateway_parts.input_delivery_service import (
        _gateway_turn_lifecycle_locked,
    )

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    request_id = "gw-orphan-projection"
    for path in (paths.responses, paths.done, paths.failed):
        path.mkdir(parents=True, exist_ok=True)
    (paths.responses / f"{request_id}.json").write_text(
        json.dumps({"id": request_id, "ok": True, "response": "orphan"}),
        encoding="utf-8",
    )
    (paths.done / f"{request_id}.json").write_text(
        json.dumps({"id": request_id, "status": "done"}),
        encoding="utf-8",
    )

    assert _gateway_turn_lifecycle_locked(paths, request_id) == "unknown"

    paths.terminal.mkdir(parents=True, exist_ok=True)
    (paths.terminal / f"{request_id}.json").write_text(
        json.dumps(
            {
                "schema_version": "gateway_terminal_request.v1",
                "id": request_id,
                "terminal_response": {"id": request_id, "ok": True},
            }
        ),
        encoding="utf-8",
    )
    assert _gateway_turn_lifecycle_locked(paths, request_id) == "terminal"


def test_input_queue_refuses_orphan_projection_without_canonical(tmp_path) -> None:
    import pytest

    from agent_py_agent.agent.gateway_parts.input_delivery_service import (
        gateway_input_transition,
        load_or_prepare_gateway_input_locked,
        queue_gateway_input_locked,
    )
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    paths = gateway_paths(agent)
    request_id = "gw-orphan-queue"
    digest = "stable-input-digest"
    prepared = {
        "id": request_id,
        "kind": "ask",
        "goal": "must not overwrite orphan result",
        "metadata": {"client_input_digest": digest},
    }
    with gateway_input_transition(paths, request_id):
        receipt, created = load_or_prepare_gateway_input_locked(
            paths,
            request_id=request_id,
            client_input_digest=digest,
            client_message_id="msg-orphan",
            guidance_dedupe_key="guidance/orphan",
            prepared_request=prepared,
        )
        assert created is True
        paths.responses.mkdir(parents=True, exist_ok=True)
        (paths.responses / f"{request_id}.json").write_text(
            json.dumps({"id": request_id, "ok": True}),
            encoding="utf-8",
        )
        with pytest.raises(DataCorruptionError):
            queue_gateway_input_locked(paths, receipt)

    assert not (paths.inbox / f"{request_id}.json").exists()


# LLM: 回归（2026-09-11）：像 COMPACT_FIXED_PREFIX_TOO_LARGE 这种"当前模型窗口根本装不下"的失败，
#   重试永远不会成功。统一回"请稍后重试"会让用户一直等一个不可能成功的操作；必须如实回报失败码与原话。
# 函数用途: 验证 typed 压缩失败被如实上报而不是被折成通用失败。
def test_manual_compact_reports_typed_failure_instead_of_generic_retry(tmp_path) -> None:
    class SummaryBackend:
        name = "summary-test"
        # 显式声明一个没按窗口夹取的发送上限：后端上的 max_tokens 就是实际发送值，compact 预算原样使用它。
        # 原来靠“替身没有 max_tokens 时回退到未夹取的配置值”造出这个形态，回退现已按窗口夹取。
        max_tokens = 16_314
        # 有 Home 时目录未选模型，作用域内配置不带窗口；注入的替身自报 20k 窗口（供应商事实），保持同一形态。
        context_window_tokens = 20_000

        def probe_tool_capability(self):
            return _native_test_capability(self.name, "local://manual-compact-typed-failure")

        def generate(self, prompt: str, **_kwargs) -> ModelResponse:
            return ModelResponse(text="已保留的会话摘要", backend=self.name)

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            # 故意保留"窗口 20k 但输出预算没夹"的形态：压缩守卫必须 fail-closed 拒绝，
            # 并且把 typed 失败码如实报出来（这正是它该怎么表现）。
            model_context_window_tokens=20_000,
            gateway_per_user_owner_scoping=False,
        ),
        tmp_path,
    )
    agent.backend = SummaryBackend()
    paths = gateway_paths(agent)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    for role in ("user", "assistant"):
        agent.conversation_store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": role,
                "content": f"需要压缩的 {role} 消息",
                "channel": "feishu",
            }
        )

    result = execute_gateway_conversation_control(
        agent,
        paths,
        _command("/compact 优先保留未完成事项"),
        _scope(),
    )

    assert result.ok is False
    assert result.error_code == "COMPACT_FIXED_PREFIX_TOO_LARGE"
    assert "无法容纳" in result.message
    assert "请稍后重试" not in result.message


# LLM: 仅测试侧子进程合同错误；stage先记录原失败阶段，清理不得把超时或异常改签为成功。
# 类用途: 保留启动/行为门失败、原stderr和自有child是否回收，供回归断言与pytest报告核对。
class _StopFixtureChildFailure(AssertionError):
    # LLM: 不执行IO或操作进程；字段是测试观察事实，不成为产品状态或停止权限。
    # 函数用途: 创建能保留原失败阶段和清理结果的测试异常。
    def __init__(self, stage):
        super().__init__(stage)
        self.stage = stage
        self.stdout = b""
        self.stderr = b""
        self.child_returncode = None
        self.child_reaped = False
        self.cleanup_error = None


# LLM: 只读本次私有握手目录中的有界普通叶；身份错、链接、格式错直接失败，不从文本猜就绪。
# 函数用途: 核对同一child的ready/start/entered结构化事实；缺叶只表示尚未发表。
def _read_stop_fixture_phase(path, *, token, pid, phase):
    import stat

    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise ValueError("子进程握手叶不是有界普通文件")
    with path.open("rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096 or json.loads(raw) != {"token": token, "pid": pid, "phase": phase}:
        raise ValueError("子进程握手身份不匹配")
    return True


# LLM: 只写本次私有握手目录，atomic replace发表一个固定阶段；不得写产品目录或复用其它child事实。
# 函数用途: 让父子进程互相确认同一pid/token的准备、放行与进入事实。
def _write_stop_fixture_phase(directory, *, token, pid, phase):
    target = directory / (phase + ".json")
    if target.exists():
        raise FileExistsError("拒绝覆盖子进程阶段事实")
    pending = directory / (phase + ".tmp")
    pending.write_text(json.dumps({"token": token, "pid": pid, "phase": phase}), encoding="utf-8")
    pending.replace(target)


# LLM: 原模块导入与无执行体的准备完成后发表 ready；有界等待 parent 的同身份 start。
# 函数用途: 发表ready，收到准确放行后发表entered；原entry及退出仍受parent单一5秒行为门约束。
def _await_stop_fixture_child_start():
    import os

    directory = Path(sys.argv[-3])
    token = sys.argv[-2]
    deadline = time.monotonic() + float(sys.argv[-1])
    pid = os.getpid()
    _write_stop_fixture_phase(directory, token=token, pid=pid, phase="ready")
    while not _read_stop_fixture_phase(directory / "start.json", token=token, pid=pid, phase="start"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("子进程等待entry放行超时")
        time.sleep(min(0.01, remaining))
    _write_stop_fixture_phase(directory, token=token, pid=pid, phase="entered")


# LLM: 仅测试侧启动/回收本次Popen；准备默认30秒，放行entry到清理及解释器真实退出总5秒，不累计放大。
# 函数用途: 用私有文件握手分开冷导入、夹具准备与原行为门；stdout/stderr 落临时文件。
def _run_stop_fixture_child(script, arguments, *, cwd, environment, handshake_root,
                            startup_timeout=30.0, behavior_timeout=5.0):
    import math
    import subprocess
    import tempfile
    import uuid

    if any(not math.isfinite(value) or value <= 0 for value in (startup_timeout, behavior_timeout)):
        raise ValueError("测试预算必须是有限正数")
    with tempfile.TemporaryDirectory(dir=handshake_root, prefix="stop-child-", ignore_cleanup_errors=True) as name:
        directory = Path(name)
        token = uuid.uuid4().hex
        command = [sys.executable, "-B", "-c", script, *arguments, str(directory), token, str(startup_timeout)]
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            started = time.monotonic()
            process = subprocess.Popen(command, cwd=cwd, env=environment, stdout=stdout, stderr=stderr)
            stage = "startup"
            try:
                deadline = started + startup_timeout
                while not _read_stop_fixture_phase(directory / "ready.json", token=token, pid=process.pid, phase="ready"):
                    if process.poll() is not None:
                        raise _StopFixtureChildFailure("startup_exit")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _StopFixtureChildFailure("startup_timeout")
                    time.sleep(min(0.01, remaining))
                if time.monotonic() > deadline:
                    raise _StopFixtureChildFailure("startup_timeout")
                if process.poll() is not None:
                    raise _StopFixtureChildFailure("startup_exit")
                stage = "behavior"
                deadline = time.monotonic() + behavior_timeout
                _write_stop_fixture_phase(directory, token=token, pid=process.pid, phase="start")
                try:
                    process.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired as error:
                    raise _StopFixtureChildFailure("behavior_timeout") from error
                if time.monotonic() > deadline:
                    raise _StopFixtureChildFailure("behavior_timeout")
                if process.returncode != 0:
                    raise _StopFixtureChildFailure("behavior_exit")
                if not _read_stop_fixture_phase(directory / "entered.json", token=token, pid=process.pid, phase="entered"):
                    raise _StopFixtureChildFailure("behavior_not_entered")
            except BaseException as error:
                failure = error if isinstance(error, _StopFixtureChildFailure) else _StopFixtureChildFailure(stage + "_error")
                try:
                    if process.poll() is None:
                        try:
                            process.kill()
                        except OSError:
                            if process.poll() is None:
                                raise
                    process.wait(timeout=5)
                except BaseException as cleanup_error:
                    failure.cleanup_error = repr(cleanup_error)
                stdout.seek(0)
                stderr.seek(0)
                failure.stdout, failure.stderr = stdout.read(), stderr.read()
                failure.child_returncode = process.poll()
                failure.child_reaped = process.poll() is not None
                failure.args = (failure.stage + ": " + failure.stderr.decode("utf-8", "replace"),)
                if not isinstance(error, Exception) or failure is error:
                    raise
                raise failure from error
            stdout.seek(0)
            stderr.seek(0)
            return subprocess.CompletedProcess(command, process.returncode, stdout.read(), stderr.read())


# LLM: 子解释器业务仍由原sys.executable加载；只显式挂原测试资源/pytest依赖；准备30秒与entry+cleanup+退出总5秒分开。
# 原异常注入、非daemon枚举及所有业务断言保持；超时只回收本次child，不签原full或发行通过。
# 函数用途: 在原stop正例关键入口注入失败，要求预期异常仍存在且无非daemon线程阻塞退出。
@pytest.mark.parametrize('case', ['http', 'slow_close'])
def test_stop_fixture_exception_path_never_leaves_a_live_worker(tmp_path, case):
    import os

    script = r'''
import importlib.util
import sys
import threading
import types
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
import agent_py_agent.agent
root = Path(sys.argv[1])
case = sys.argv[2]
test_file = Path(sys.argv[3]).resolve(strict=True)
pytest_dependencies = Path(sys.argv[4]).resolve(strict=True)
sys.path.append(str(pytest_dependencies))
# 只补 tests 命名空间；生产 package.__path__ 保持当前解释器原解析结果。
tests = types.ModuleType('agent_py_agent.tests')
tests.__path__ = [str(test_file.parent)]
sys.modules[tests.__name__] = tests
spec = importlib.util.spec_from_file_location('agent_py_agent.tests.test_gateway_conversation_control', test_file)
assert spec is not None and spec.loader is not None
controls = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = controls
spec.loader.exec_module(controls)
if case == 'http':
    entry_arguments = controls._prepare_http_live_window_stop(root)
    entry = controls._exercise_http_live_window_stop
    patch_name = '_http_host_headers'
    error = HTTPError('http://127.0.0.1/owned-test', 403, 'synthetic rejection', {}, None)
else:
    entry_arguments = (root,)
    entry = controls.test_stop_ack_is_bounded_when_provider_transport_close_blocks
    patch_name = 'execute_gateway_conversation_control'
    error = RuntimeError('synthetic control failure')
controls._await_stop_fixture_child_start()
with patch.object(controls, patch_name, side_effect=error):
    try:
        entry(*entry_arguments)
    except type(error):
        pass
    else:
        raise AssertionError('injected failure must remain visible')
assert not [thread for thread in threading.enumerate() if thread is not threading.main_thread() and not thread.daemon]
'''
    environment = {'PATH': os.defpath, 'HOME': str(tmp_path / 'host-home'),
        'MY_AGENT_HOME': str(tmp_path / 'host-home' / '.my-agent'), 'PYTHONDONTWRITEBYTECODE': '1'}
    if "PYTHON_GIL" in os.environ:
        environment["PYTHON_GIL"] = os.environ["PYTHON_GIL"]
    result = _run_stop_fixture_child(script, [str(tmp_path / 'work'), case,
        str(Path(__file__).resolve()), str(Path(pytest.__file__).resolve().parent.parent)],
        cwd=Path(__file__).resolve().parents[2], environment=environment, handshake_root=tmp_path)
    assert result.returncode == 0, result.stderr.decode('utf-8', 'replace')


# LLM: 仅生成小型合成child，真实写私有ready/start/entered事实；不导入产品或替代原两个fixture。
# 函数用途: 给失败合同负例提供独立子进程数据，避免用mock把回收或行为期限测绿。
def _stop_fixture_probe_script(body, *, wrong_identity=False, enter=True):
    return r"""
import json
import os
import sys
import time
from pathlib import Path
directory = Path(sys.argv[-3])
token = sys.argv[-2]
pid = os.getpid()
# LLM: Synthetic child only; atomically publish its private protocol leaf.
# 函数用途: 负例子进程写本次私有阶段事实，不触碰产品数据。
def write(phase, use_token):
    pending = directory / (phase + '.tmp')
    pending.write_text(json.dumps({'token': use_token, 'pid': pid, 'phase': phase}))
    pending.replace(directory / (phase + '.json'))
write('ready', TOKEN_VALUE)
deadline = time.monotonic() + float(sys.argv[-1])
while not (directory / 'start.json').exists():
    if time.monotonic() >= deadline:
        raise TimeoutError('probe start deadline')
    time.sleep(0.01)
ENTER_STATEMENT
""".replace('TOKEN_VALUE', "'wrong-token'" if wrong_identity else 'token').replace(
        'ENTER_STATEMENT', "write('entered', token)" if enter else '') + body


# LLM: 只启动本次临时合成child；参数、HOME和工作目录全部属于当前测试，不接真实产品配置。
# 函数用途: 为负例提供原helper的最小调用，预算由用例显式收紧，不修改正式30+5默认值。
def _run_stop_fixture_probe(tmp_path, script, *, startup_timeout=2.0, behavior_timeout=0.2):
    import os

    environment = {'PATH': os.defpath, 'HOME': str(tmp_path / 'home'), 'MY_AGENT_HOME': str(tmp_path / 'home/my-agent'),
        'PYTHONDONTWRITEBYTECODE': '1'}
    return _run_stop_fixture_child(script, [], cwd=tmp_path, environment=environment, handshake_root=tmp_path,
        startup_timeout=startup_timeout, behavior_timeout=behavior_timeout)


def test_stop_fixture_startup_deadline_never_ready_reaps_own_child(tmp_path, record_property):
    with pytest.raises(_StopFixtureChildFailure) as caught:
        _run_stop_fixture_probe(tmp_path, 'import time; time.sleep(60)', startup_timeout=0.2)
    assert caught.value.stage == 'startup_timeout'
    assert caught.value.child_reaped and caught.value.child_returncode is not None
    assert caught.value.cleanup_error is None
    record_property('failure_stage', caught.value.stage)
    record_property('child_reaped', caught.value.child_reaped)


def test_stop_fixture_behavior_deadline_stuck_entry_keeps_failure(tmp_path, record_property):
    with pytest.raises(_StopFixtureChildFailure) as caught:
        _run_stop_fixture_probe(tmp_path, _stop_fixture_probe_script('time.sleep(60)'))
    assert caught.value.stage == 'behavior_timeout'
    assert caught.value.child_reaped and caught.value.child_returncode is not None
    assert caught.value.cleanup_error is None
    record_property('failure_stage', caught.value.stage)
    record_property('child_reaped', caught.value.child_reaped)


def test_stop_fixture_child_exception_is_preserved_after_reap(tmp_path, record_property):
    with pytest.raises(_StopFixtureChildFailure) as caught:
        _run_stop_fixture_probe(tmp_path, _stop_fixture_probe_script("raise RuntimeError('original-child-error')"))
    assert caught.value.stage == 'behavior_exit'
    assert b'RuntimeError: original-child-error' in caught.value.stderr
    assert caught.value.child_reaped and caught.value.child_returncode != 0
    record_property('failure_stage', caught.value.stage)
    record_property('child_reaped', caught.value.child_reaped)


def test_stop_fixture_wrong_ready_identity_cannot_start_entry(tmp_path, record_property):
    with pytest.raises(_StopFixtureChildFailure) as caught:
        _run_stop_fixture_probe(tmp_path, _stop_fixture_probe_script('time.sleep(60)', wrong_identity=True))
    assert caught.value.stage == 'startup_error'
    assert caught.value.child_reaped and caught.value.child_returncode is not None
    record_property('failure_stage', caught.value.stage)
    record_property('child_reaped', caught.value.child_reaped)


def test_stop_fixture_ready_exit_without_entry_is_not_success(tmp_path, record_property):
    with pytest.raises(_StopFixtureChildFailure) as caught:
        _run_stop_fixture_probe(tmp_path, _stop_fixture_probe_script('pass', enter=False))
    assert caught.value.stage == 'behavior_not_entered'
    assert caught.value.child_reaped and caught.value.child_returncode == 0
    record_property('failure_stage', caught.value.stage)
    record_property('child_reaped', caught.value.child_reaped)


def test_stop_fixture_default_startup30_and_behavior5_remain_explicit():
    import inspect

    parameters = inspect.signature(_run_stop_fixture_child).parameters
    assert parameters['startup_timeout'].default == 30.0
    assert parameters['behavior_timeout'].default == 5.0


# LLM: 只延迟parent对真实ready叶的读回，child仍受真实Popen管理；不得把迟到观察签成startup通过。
# 函数用途: 用真实child和窄预算覆盖read返回已过截止的调度窗口，保留失败阶段及回收断言。
def test_stop_fixture_late_ready_observation_cannot_pass_startup(tmp_path, monkeypatch, record_property):
    original_read = _read_stop_fixture_phase

    # LLM: 只给本负例制造parent读回延后，不修改child或原测试预算。
    # 函数用途: 在真实ready已经读到后延迟返回，使末门必须重新核deadline。
    def delayed_read(path, **identity):
        ready = original_read(path, **identity)
        if ready and identity["phase"] == "ready":
            time.sleep(0.25)
        return ready

    monkeypatch.setattr(sys.modules[__name__], "_read_stop_fixture_phase", delayed_read)
    script = _stop_fixture_probe_script("pass").replace(
        "time.monotonic() + float(sys.argv[-1])", "time.monotonic() + 2.0")
    with pytest.raises(_StopFixtureChildFailure) as caught:
        _run_stop_fixture_probe(tmp_path, script, startup_timeout=0.2)
    assert caught.value.stage == "startup_timeout"
    assert caught.value.child_reaped and caught.value.child_returncode is not None
    record_property("failure_stage", caught.value.stage)
    record_property("child_reaped", caught.value.child_reaped)


@pytest.mark.parametrize('explicit', [False, True])
def test_controls_keep_old_completed_running_claim_without_reading_terminal_history(tmp_path, monkeypatch, explicit):
    agent = SimpleAgent(AgentConfig(model_backend='echo', gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    thread, link = _bind_durable_task(agent, 'old-handoff')
    assert agent.conversation_store.claims.acquire({'thread_id': thread.thread_id, 'task_id': link.task_id,
        'reason': 'user_guidance', 'lease_seconds': 300}) is not None
    agent.conversation_store.tasks.update_status({'task_id': link.task_id, 'status': 'completed', 'expected_status': 'active'})
    for number in range(160):
        _, historical = _bind_durable_task(agent, f'terminal-{number}')
        agent.conversation_store.tasks.update_status({'task_id': historical.task_id, 'status': 'completed', 'expected_status': 'active'})
    latest = agent.conversation_store.threads.load(thread.thread_id)
    assert link.task_id not in latest.task_ids and link.task_id not in latest.active_task_ids
    tasks = agent.conversation_store.tasks
    monkeypatch.setattr(tasks, 'list_report', lambda *a, **k: pytest.fail('控制不得读取终态全史'))
    calls = {'policies': 0, 'claims': 0, 'links': 0}
    policies = agent.conversation_store.progress.list_report
    claims = agent.conversation_store.claims.load_report
    point = tasks.link_report
    def read_policies(*args, **kwargs):
        calls['policies'] += 1
        return policies(*args, **kwargs)
    def read_claims(*args, **kwargs):
        calls['claims'] += 1
        return claims(*args, **kwargs)
    def read_point(*args, **kwargs):
        calls['links'] += 1
        return point(*args, **kwargs)
    monkeypatch.setattr(agent.conversation_store.progress, 'list_report', read_policies)
    monkeypatch.setattr(agent.conversation_store.claims, 'load_report', read_claims)
    monkeypatch.setattr(tasks, 'link_report', read_point)
    active = control_service._active_conversation_task(agent, _scope(), task_id=link.task_id if explicit else '')
    assert active is not None and active.payload['id'] == link.task_id
    assert calls == {'policies': 1, 'claims': 1, 'links': 1}
    assert control_service._durable_task_is_current(agent, active)
    assert link.task_id in control_service._session_protected_task_ids(agent.conversation_store, thread.thread_id)
    assert control_service._named_durable_statuses(agent, paths, _scope()) == ()
    steered = execute_gateway_conversation_control(agent, paths, _command('/btw 补充隔离测试要求'), _scope())
    assert steered.ok and steered.request_id == link.task_id
    assert [entry.message for entry in agent.conversation_store.guidance.pending('task', link.task_id)] == ['补充隔离测试要求']
    scope = _scope()
    if explicit:
        paths.processing.mkdir(parents=True, exist_ok=True)
        payload = _request('handoff-ingress')
        payload['conversation_runtime'] = {'thread_id': thread.thread_id, 'task_id': link.task_id, 'task_path': ''}
        write_json_file(paths.processing / 'handoff-ingress.json', payload)
        scope = replace(scope, metadata={'expected_turn_id': 'handoff-ingress'})
    stopped = execute_gateway_conversation_control(agent, paths, _command('/stop'), scope)
    assert stopped.ok and stopped.request_id == ('handoff-ingress' if explicit else link.task_id)
    assert tasks.load(link.task_id).status == 'interrupted'
    assert tasks.load('terminal-159').status == 'completed'


def test_control_active_link_corruption_still_refuses_target_and_leftover_stop(tmp_path, monkeypatch):
    agent = SimpleAgent(AgentConfig(model_backend='echo', gateway_per_user_owner_scoping=False), tmp_path)
    thread, link = _bind_durable_task(agent, 'broken-active')
    agent.conversation_store.storage.task_path(link.task_id).write_text('{broken')
    monkeypatch.setattr(agent.conversation_store.tasks, 'list_report', lambda *a, **k: pytest.fail('不得全史回退'))
    assert control_service._active_conversation_task(agent, _scope()) is None
    with pytest.raises(ValueError):
        control_service._session_protected_task_ids(agent.conversation_store, thread.thread_id)


def test_control_running_identity_without_its_link_stays_unknown(tmp_path, monkeypatch):
    agent = SimpleAgent(AgentConfig(model_backend='echo', gateway_per_user_owner_scoping=False), tmp_path)
    thread, link = _bind_durable_task(agent, 'missing-handoff')
    assert agent.conversation_store.claims.acquire({'thread_id': thread.thread_id, 'task_id': link.task_id,
        'reason': 'user_guidance', 'lease_seconds': 300}) is not None
    agent.conversation_store.tasks.update_status({'task_id': link.task_id, 'status': 'completed', 'expected_status': 'active'})
    agent.conversation_store.storage.task_path(link.task_id).unlink()
    monkeypatch.setattr(agent.conversation_store.tasks, 'list_report', lambda *a, **k: pytest.fail('不得全史回退'))
    assert control_service._active_conversation_task(agent, _scope(), task_id=link.task_id) is None
    links, errors, state = control_service._control_conversation_links_snapshot(agent.conversation_store, thread.thread_id)
    assert not links and errors and state['running_task_ids'] == [link.task_id]
