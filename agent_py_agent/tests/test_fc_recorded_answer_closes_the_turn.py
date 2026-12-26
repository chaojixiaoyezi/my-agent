"""最终回答已经写进会话，只差收尾时网关被强杀：重启后用这条回答收尾，不让模型再做一遍。

以前会整轮重跑：第二份回答送到了眼前，却进不了会话（一个请求只收一条完成的回答）。重开窗口只剩第一份，带着子代理结果的
第二份就看不到了。真实执行网关领取、重启恢复和接手，只有模型由脚本代替。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import store_claims
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import daemon_metadata, read_json_file, request_execution
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _ask, _owner_agent, _Wire, http
from agent_py_agent.tests.test_fc_resumed_turn_keeps_later_messages import (
    _later,
    _states,
    _store_of,
)
from agent_py_agent.tests.test_gateway_restart_resume import _drive, _recover


class _Killed(BaseException):
    """进程在这一刻没了：后面的代码一行也不执行。"""


def _killed(*_args):
    raise _Killed


def _answers(store, thread, rid):
    return [row.content for row in store.messages.recent(thread)
            if row.role == "assistant" and row.metadata.get("gateway_request_id") == rid]


@pytest.mark.parametrize("owner", ("tui", "feishu"))
def test_a_recorded_answer_closes_the_turn_after_a_kill(tmp_path, monkeypatch, owner):
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    rid, pending, _ = _ask(paths, agent, owner, "整理今天的记录")
    claim = claim_request(paths, pending)
    first = _Wire(None)
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=4) as pool:
        patch.setattr(http, "post_json", first)
        patch.setattr(request_execution, "_finalize_gateway_response", _killed)
        with pytest.raises(_Killed):
            _drive(agent, paths, claim, GatewayRequestContinuations(pool))
    asked = read_json_file(claim.path)
    thread = asked["conversation_claim"]["thread_id"]
    [answer] = _answers(_store_of(agent, asked), thread, rid)
    assert first.main_calls == 1 and answer
    assert asked["status"] == "processing" and not (paths.terminal / claim.path.name).exists()

    monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    successor = _owner_agent(tmp_path, owner)
    assert _recover(paths, successor)["requeued"] == 1
    store = _store_of(successor, asked)
    second = _Wire(None)
    monkeypatch.setattr(http, "post_json", second)
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(successor, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
    closed = read_json_file(paths.terminal / claim.path.name)["terminal_response"]
    assert (closed["ok"], closed["status"], closed["response"]) == (True, "done", answer)
    assert second.main_calls == 0
    assert _answers(store, thread, rid) == [answer]


def _row(store, thread, rid, content, part="final", reason="completed", role="assistant"):
    store.messages.append({"thread_id": thread, "role": role, "content": content, "metadata": {
        "gateway_request_id": rid, "assistant_part_id": part, "turn_end_reason": reason,
        "delivery_artifacts": [{"artifact_id": "a-1", "path": "", "name": "表.xlsx", "kind": "file", "ok": True}]}})


def test_only_the_finished_answer_of_the_same_request_counts(tmp_path):
    store = ConversationStore(tmp_path)
    again = {"active_turn_recovery": {"schema_version": "gateway_active_turn_recovery.v1", "request_id": "gwreq-1"}}
    thread = store.threads.create(title="整理").thread_id
    context = SimpleNamespace(agent=SimpleNamespace(conversation_store=store), request=again, request_id="gwreq-1")
    here = SimpleNamespace(thread_id=thread)

    def found():
        return request_execution._recorded_final_result(context, here, "整理")

    assert found() is None
    _row(store, thread, "gwreq-1", "整理", role="user")
    _row(store, thread, "gwreq-0", "别的问题的回答")
    _row(store, thread, "gwreq-1", "做到一半说的话", part="commentary-1")
    _row(store, thread, "gwreq-1", "被停下的回答", reason="interrupted")
    assert found() is None
    _row(store, thread, "gwreq-1", "做完了")
    _row(store, thread, "gwreq-2", "后来的后台消息")
    result = found()
    assert (result.response, result.runtime_source, result.delivery_artifacts[0]["name"]) == (
        "做完了", "gateway_recorded_answer", "表.xlsx")
    context.request = {}
    assert found() is None


@pytest.mark.parametrize("owner", ("tui", "feishu"))
def test_a_message_that_came_just_before_the_kill_is_not_dropped(tmp_path, monkeypatch, owner):
    """回答写完、还没收尾时又来的一句：和平常收尾一样从这一轮退回，由入口另起一轮；不能记成已经答过。"""
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    rid, pending, _ = _ask(paths, agent, owner, "整理今天的记录")
    claim = claim_request(paths, pending)
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=4) as pool:
        patch.setattr(http, "post_json", _Wire(None))
        patch.setattr(request_execution, "_finalize_gateway_response", _killed)
        patch.setattr(request_execution, "_settle_pending_gateway_guidance", lambda *_args: None)
        with pytest.raises(_Killed):
            _drive(agent, paths, claim, GatewayRequestContinuations(pool))
    asked = read_json_file(claim.path)
    _later(_store_of(agent, asked), rid, "再查一下昨天的", "submitted", asked["conversation_claim"]["thread_id"])

    monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    successor = _owner_agent(tmp_path, owner)
    assert _recover(paths, successor)["requeued"] == 1
    store = _store_of(successor, asked)
    assert _states(store, "再查一下昨天的") == ["pending"]
    monkeypatch.setattr(http, "post_json", _Wire(None))
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(successor, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
    assert read_json_file(paths.terminal / claim.path.name)["terminal_response"]["ok"] is True
    assert _states(store, "再查一下昨天的") == ["rejected"]
