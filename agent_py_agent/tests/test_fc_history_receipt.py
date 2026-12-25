"""另一位读者收完历史队列后，旧回执不能确认刚到的请求。"""
from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
from agent_py_agent.tests.test_fc_history_waiting import _copied, _finished, _waiting
from agent_py_agent.tests.test_fc_history_waiting import gateway as _gateway

gateway = _gateway


def test_history_ack_needs_the_original_request_id(gateway, monkeypatch):
    first, second = GatewayHistoryIndex(gateway), GatewayHistoryIndex(gateway)
    _finished(gateway, "first")
    answer = first._answer_of
    reads = []

    def interleave(request_id):
        reads.append(request_id)
        second.take()
        assert not _waiting(gateway)
        _finished(gateway, "next")
        return answer(request_id)

    monkeypatch.setattr(first, "_answer_of", interleave)
    first.take()
    assert reads == ["first"]
    assert _waiting(gateway) == ["next"]
    assert second.get("next")["response"] == "答复next"
    assert _copied(gateway) == ["first", "next"]
