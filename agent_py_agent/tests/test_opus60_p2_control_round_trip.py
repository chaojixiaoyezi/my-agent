"""60-TUI 2.9 回归：插话 → 停止 → /new → 下一回合往返；停止绑定原请求跨重排代次，/new 等到本窗口绑定指向实际继任线程。

现场：控制操作 47 次 EXECUTION_TARGET_CHANGED、5 次 THREAD_SUCCESSOR_CHANNEL_AMBIGUOUS。供应商瞬时失败让出执行槽后，
同一请求以新 claim/attempt 重新认领，用户对原请求发出的停止被当成过期目标拒绝。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    execute_gateway_conversation_control,
    steer_active_conversation_if_running,
)
from agent_py_agent.agent.gateway_parts.execution_target import read_gateway_execution_target
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.settings import AgentConfig


def _window(conversation="c-1"):
    return {"channel": "feishu", "channel_conversation_id": conversation, "channel_user_id": "u-1",
            "canonical_user_id": "u-1"}


def _owned(agent, conversation="c-1"):
    home = agent.home_paths
    return {**_window(conversation), "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir)}


def _command(text):
    command = parse_conversation_control(text)
    assert command is not None
    return command


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    interrupts = []
    monkeypatch.setattr(control_service, "interrupt_by_name", lambda name: interrupts.append(name) or False)
    return agent, paths, interrupts


def _run(agent, paths, request_id, *, attempt):
    """在临时原账里让前台请求以给定 attempt 持有本窗口线程的执行车道（不调用模型）。"""
    store = agent.conversation_store
    path = paths.processing / f"{request_id}.json"
    write_json_file(path, {
        "id": request_id, "request_id": request_id, "kind": "ask", "goal": "整理资料", "status": "processing",
        "turn_phase": "open", "execution_attempt_id": attempt, "user_id": "u-1",
        "metadata": {"user_id": "u-1", "channel": "feishu"}, "conversation": _window(),
    })
    thread = store.threads.get_or_create(_owned(agent))
    GatewayTaskBindingWriter(path, request_id, execution_attempt_id=attempt).bind_conversation_claim(thread.thread_id)
    claim = store.claims.acquire({"thread_id": thread.thread_id, "task_id": f"gateway:{request_id}",
                                  "reason": "gateway_foreground_turn"})
    assert claim
    return path, thread, claim


def _bound(message_id, target):
    return GatewayControlScope("u-1", "feishu", "c-1", metadata={
        "message_id": message_id, "expected_turn_id": target.turn_id, "expected_execution": target.to_dict()})


def test_steer_stop_new_next_turn_round_trip(gateway):
    agent, paths, interrupts = gateway
    store = agent.conversation_store
    path, thread, first_claim = _run(agent, paths, "req-1", attempt="attempt-1")
    snapshot = read_gateway_execution_target(paths, store, thread.thread_id)
    assert snapshot is not None and snapshot.turn_id == "req-1"

    steer = steer_active_conversation_if_running(agent, paths, message="顺便补充一句", scope=_bound("steer-1", snapshot))
    assert steer is not None and steer.ok and steer.request_id == "req-1"

    # 供应商瞬时失败让出执行槽：同一请求重排后以新 claim/attempt 重新认领（新代次）。
    store.claims.finish({"thread_id": thread.thread_id, "claim_id": first_claim["claim_id"], "status": "finished"})
    _path, _thread, second_claim = _run(agent, paths, "req-1", attempt="attempt-2")
    current = read_gateway_execution_target(paths, store, thread.thread_id)
    assert current.claim_id == second_claim["claim_id"] != snapshot.claim_id

    stopped = execute_gateway_conversation_control(agent, paths, _command("/stop"), _bound("stop-1", snapshot))
    assert stopped.error_code != "EXECUTION_TARGET_CHANGED", stopped
    assert read_json_file(path)["cancel_requested"] is True, "停止应落在原请求的当前代次"
    assert control_service.conversation_claim_interrupt_name(second_claim["claim_id"]) in interrupts

    created = execute_gateway_conversation_control(
        agent, paths, _command("/new"), GatewayControlScope("u-1", "feishu", "c-1", metadata={"message_id": "new-1"}))
    assert created.ok, created
    successor = created.details["thread_id"]
    assert successor != thread.thread_id and created.details["binding_confirmed"] is True
    assert store.threads.resolve(**{key: _window()[key] for key in
                                    ("channel", "channel_conversation_id", "channel_user_id")}).thread_id == successor

    # 下一回合落在继任线程；迟到的旧停止不得改投到下一回合。
    next_path, next_thread, _claim = _run(agent, paths, "req-2", attempt="attempt-3")
    assert next_thread.thread_id == successor
    late = execute_gateway_conversation_control(agent, paths, _command("/stop"), _bound("stop-late", snapshot))
    assert not late.ok and late.error_code == "EXECUTION_TARGET_CHANGED"
    assert not read_json_file(next_path).get("cancel_requested")


def test_old_snapshot_never_stops_a_different_request(gateway):
    agent, paths, _interrupts = gateway
    store = agent.conversation_store
    _path, thread, first_claim = _run(agent, paths, "req-a", attempt="attempt-a")
    snapshot = read_gateway_execution_target(paths, store, thread.thread_id)
    store.claims.finish({"thread_id": thread.thread_id, "claim_id": first_claim["claim_id"], "status": "finished"})
    other_path, _thread, _claim = _run(agent, paths, "req-b", attempt="attempt-b")
    stopped = execute_gateway_conversation_control(agent, paths, _command("/stop"), _bound("stop-a", snapshot))
    assert stopped.error_code == "EXECUTION_TARGET_CHANGED"
    assert not read_json_file(other_path).get("cancel_requested")


def test_new_creates_the_successor_for_the_requesting_window_only(gateway):
    agent, paths, _interrupts = gateway
    store = agent.conversation_store
    thread = store.threads.get_or_create(_owned(agent, "c-1"))
    store.threads.bind_channel({"thread_id": thread.thread_id, **_owned(agent, "c-2")})
    # 通道索引仍把 c-1 解析到本线程，但线程上缺 c-1 的绑定行，只剩 c-2 一个（旧行为会把新会话建给 c-2）。
    store.threads.update_atomic(thread.thread_id, lambda row: replace(row, channel_bindings=tuple(
        binding for binding in row.channel_bindings if binding.channel_conversation_id != "c-1")))
    created = execute_gateway_conversation_control(
        agent, paths, _command("/new"), GatewayControlScope("u-1", "feishu", "c-1", metadata={"message_id": "new-c1"}))
    assert created.ok, created
    successor = store.threads.load(created.details["thread_id"])
    assert [binding.channel_conversation_id for binding in successor.channel_bindings] == ["c-1"], \
        "新会话必须建给发出 /new 的窗口"
    assert created.details["binding_confirmed"] is True
    assert store.threads.resolve(channel="feishu", channel_conversation_id="c-2",
                                 channel_user_id="u-1").thread_id == thread.thread_id, "另一个窗口不得被切走"
