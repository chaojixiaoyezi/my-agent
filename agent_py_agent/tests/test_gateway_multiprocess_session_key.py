"""1502：合成顺序键投影，不物化 owner、不读取真实会话。"""

from agent_py_agent.agent.gateway_parts.request_worker import request_conversation_key


def test_projection_input_matches_existing_sequence_key_without_thread_materialization(monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_worker

    function = getattr(request_worker, "request_conversation_parts", None)
    assert callable(function)
    payload = {"metadata": {"user_id": "fallback"}, "conversation": {
        "channel": "synthetic", "canonical_user_id": "alice", "channel_conversation_id": "chat/a"}}
    assert function(payload) == ("alice", "synthetic", "chat/a")
    assert request_conversation_key(payload) == "\x1f".join(function(payload))
    assert function({}) == ()
    assert request_conversation_key({}) == ""
