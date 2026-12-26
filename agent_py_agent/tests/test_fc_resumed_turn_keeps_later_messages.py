"""一轮还在回答时，同一个人又发了几句，这几句已经并进这一轮。这时网关停了或被强杀，重启后整轮重跑：后发的几句也要一起答，不能丢。

以前模型看过的那几句已经记成消费，重跑时不再带上，回答只剩第一句，也没有任何提示；发出去还没得到答复的，最后只告诉用户
“无法确认”。真实执行网关领取、重启恢复和重跑，只有模型由脚本代替。
"""
from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.conversation import store_claims
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import daemon_metadata, read_json_file, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.tests.kept_helpers import kept_json, kept_paths, put_kept
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _ask, _owner_agent, _Wire, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive, _interrupt_phase, _recover


def _later(store, turn, text, state, thread="thread-fixture"):
    """后发的一句，停在给定的那一步：pending 没认领、reserved 已预留、submitted 发出去没答复、consumed 模型看过。"""
    entry = store.guidance.append_once({
        "message": text, "sender": "fixture", "target_type": "request", "target_id": turn, "priority": "high",
        "delivery": "current_request", "metadata": {
            "kind": "active_turn_user_input", "record_in_transcript": True, "expected_turn_id": turn, "thread_id": thread,
            "channel_message_id": text, "gateway_input_request_id": "gwreq-msg-" + hashlib.sha256(text.encode()).hexdigest()[:12]},
    }, dedupe_key=text)
    if state != "pending":
        assert store.guidance.claim_for_turn(entry, expected_turn_id=turn, attempt_id="attempt-dead")
    if state in ("submitted", "consumed"):
        store.guidance.submissions.mark_submitted(turn, [entry], attempt_id="attempt-dead", provider_call_id="call-" + text)
    if state == "consumed":
        store.guidance.acknowledgements.consume_submitted(turn, [entry], provider_call_id="call-" + text, consuming_task_id=turn)
    return entry


def _states(store, *texts):
    return [store.guidance.receipt(text).status for text in texts]


def _store_of(agent, payload):
    """提问的人自己的会话库：飞书每人一个，不是网关主账号那一个。"""
    return request_worker._resolve_request_agent(agent, payload).conversation_store


@pytest.mark.parametrize("owner", ("tui", "feishu"))
def test_a_turn_run_again_after_a_restart_answers_every_message_it_had_taken_in(tmp_path, monkeypatch, owner):
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    rid, pending, _ = _ask(paths, agent, owner, "第一句：整理今天的记录")
    claim = claim_request(paths, pending)
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=4) as pool:
        turns = GatewayRequestContinuations(pool)
        patch.setattr(http, "post_json", _Wire("tool"))
        _interrupt_phase(patch, "between_rounds", claim, turns, [], [])
        _drive(agent, paths, claim, turns)
    asked = read_json_file(claim.path)
    texts = {state: f"后发的一句，停在 {state}" for state in ("consumed", "submitted", "reserved", "pending")}
    for state, text in texts.items():
        _later(_store_of(agent, asked), rid, text, state, asked["conversation_claim"]["thread_id"])

    monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    successor = _owner_agent(tmp_path, owner)
    assert _recover(paths, successor)["requeued"] == 1
    store = _store_of(successor, asked)
    assert _states(store, *texts.values()) == ["consumed", "pending", "pending", "pending"]
    replacement = claim_request(paths, pending)
    wire, bodies = _Wire(None), []

    def answer(request):
        reply = wire(request)
        if wire.main_calls:
            bodies.append(request.payload)
        return reply

    monkeypatch.setattr(http, "post_json", answer)
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(successor, paths, replacement, GatewayRequestContinuations(pool))
    seen = json.dumps(bodies[0], ensure_ascii=False)
    assert {state: seen.count(text) for state, text in texts.items()} == dict.fromkeys(texts, 1)
    assert seen.index("第一句：整理今天的记录") < seen.index(texts["consumed"]) < seen.index(texts["submitted"])
    assert _states(store, *texts.values()) == ["consumed"] * 4
    assert read_json_file(paths.terminal / claim.path.name)["terminal_response"]["ok"] is True


def test_a_reply_that_was_recorded_just_before_the_end_is_not_asked_for_twice(tmp_path, monkeypatch):
    """模型的答复已经采纳、只差改回执时进程没了：确认批次说了算，这一句算看过，不退回重发。"""
    store = ConversationStore(tmp_path)
    entry = _later(store, "turn-1", "只差改回执", "submitted")
    monkeypatch.setattr(store.guidance.acknowledgements, "_apply_locked", lambda _batch: (_ for _ in ()).throw(OSError("fixture")))
    with pytest.raises(OSError, match="fixture"):
        store.guidance.acknowledgements.consume_submitted("turn-1", [entry], provider_call_id="call-只差改回执")
    assert _states(store, "只差改回执") == ["submitted"]
    reopened = ConversationStore(tmp_path)
    reopened.guidance.recovery.release_dead_turn("turn-1")
    assert _states(reopened, "只差改回执") == ["consumed"]
    assert [row.message for row in reopened.guidance.recovery.consumed_in_turn("turn-1")] == ["只差改回执"]


def test_one_damaged_record_does_not_stop_the_others(tmp_path, caplog):
    store = ConversationStore(tmp_path)
    for text in ("坏的一句", "好的一句"):
        _later(store, "turn-1", text, "consumed")
    [bad] = [path for path in kept_paths(store.storage.guidance_dedupe_dir, "*.json") if kept_json(path)["dedupe_key"] == "坏的一句"]
    put_kept(bad, b"{\"status\": \"consu")
    assert [row.message for row in store.guidance.recovery.consumed_in_turn("turn-1")] == ["好的一句"]
    assert "GUIDANCE_RECEIPT_SKIPPED turn_id=turn-1" in caplog.text


def test_messages_of_another_turn_and_order_are_kept(tmp_path):
    store = ConversationStore(tmp_path)
    for turn, text in (("turn-1", "先说的"), ("turn-2", "别的回合"), ("turn-1", "后说的")):
        _later(store, turn, text, "consumed")
    _later(store, "turn-2", "别的回合还没答", "submitted")
    store.guidance.recovery.release_dead_turn("turn-1")
    assert [row.message for row in store.guidance.recovery.consumed_in_turn("turn-1")] == ["先说的", "后说的"]
    assert _states(store, "别的回合", "别的回合还没答") == ["consumed", "submitted"]


@pytest.mark.parametrize("owner", ("tui", "feishu"))
def test_the_explanation_of_an_unclear_step_covers_the_later_message(tmp_path, monkeypatch, owner):
    """停在写操作中间、结果说不准时不重做，由模型说明后停下：后补的那句也要交给它，不能只说第一句。"""
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    rid, pending, _ = _ask(paths, agent, owner, "第一句：写今天的记录")
    claim = claim_request(paths, pending)
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=4) as pool:
        turns = GatewayRequestContinuations(pool)
        patch.setattr(http, "post_json", _Wire(None))
        _interrupt_phase(patch, "side_effect", claim, turns, [], [])
        _drive(agent, paths, claim, turns)
    asked = read_json_file(claim.path)
    _later(_store_of(agent, asked), rid, "后补的一句：再写明天的", "consumed", asked["conversation_claim"]["thread_id"])

    monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    successor = _owner_agent(tmp_path, owner)
    assert _recover(paths, successor)["requeued"] == 1
    wire, bodies = _Wire(None), []

    def answer(request):
        reply = wire(request)
        if wire.main_calls:
            bodies.append(json.dumps(request.payload, ensure_ascii=False))
        return reply

    monkeypatch.setattr(http, "post_json", answer)
    with ThreadPoolExecutor(max_workers=4) as pool:
        _drive(successor, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
    assert len(bodies) == 1 and "正在核对的操作" in bodies[0]
    assert "第一句：写今天的记录" in bodies[0] and "后补的一句：再写明天的" in bodies[0]
    assert "没有重复操作" in read_json_file(paths.terminal / claim.path.name)["terminal_response"]["response"]
