"""S1-6（V2-W9）：压缩尝试事实与错误摘要带上最近一次调用的终态计数，不记录正文与 prompt，行为不变。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation import compact_request_budget as budget_module
from agent_py_agent.agent.conversation.auxiliary_model_call import AuxiliaryModelCallRequest
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError


def _request(text: str) -> AuxiliaryModelCallRequest:
    agent = SimpleNamespace(backend=SimpleNamespace(max_tokens=128),
                            config=SimpleNamespace(model_context_window_tokens=2000))
    return AuxiliaryModelCallRequest(
        agent=agent, prompt="请总结历史", system_instruction="稳定系统前缀",
        messages=[{"role": "user", "content": [{"type": "text", "text": text}]}],
        purpose="conversation_compact_summary",
    )


def _empty_length_reply(_request):
    return ModelResponse(text="", backend="fake", stop_reason="length",
                         usage={"completion_tokens": 512, "completion_tokens_details": {"reasoning_tokens": 500}})


def test_truncated_empty_replies_carry_finish_reason_and_counts(monkeypatch, caplog):
    # 推理吃满输出上限、正文为空的 length 回复：分段链耗尽尝试预算时，事实只给计数，不下“思考耗尽”的结论。
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", _empty_length_reply)
    with caplog.at_level(logging.WARNING, logger=budget_module.__name__):
        with pytest.raises(ConversationCompactError) as failure:
            budget_module.generate_bounded_compact_response(_request("私密历史片段" * 4000))
    assert failure.value.code == "COMPACT_ATTEMPT_BUDGET_EXHAUSTED"
    expected = {"finish_reason": "length", "completion_tokens": 512, "reasoning_tokens": 500, "content_chars": 0}
    attempt = failure.value if isinstance(failure.value, budget_module.CompactAttemptExhausted) else failure.value.__cause__
    assert expected.items() <= attempt.attempt_facts.items()
    assert expected.items() <= budget_module.public_compact_attempt_facts(failure.value).items()
    logged = [record.compact_attempt_budget for record in caplog.records if hasattr(record, "compact_attempt_budget")]
    assert logged and expected.items() <= logged[-1].items()
    assert "私密历史片段" not in caplog.text and "请总结历史" not in caplog.text


def test_reasoning_tokens_appear_only_when_the_provider_reports_them(monkeypatch):
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response",
                        lambda _request: ModelResponse(text="", backend="fake", stop_reason="stop",
                                                       usage={"completion_tokens": 3}))
    with pytest.raises(ConversationCompactError) as failure:
        budget_module.generate_bounded_compact_response(_request("history"))
    facts = budget_module.public_compact_attempt_facts(failure.value)
    assert facts["finish_reason"] == "stop" and facts["completion_tokens"] == 3 and "reasoning_tokens" not in facts


def test_budget_exhausted_before_any_call_reports_unknown_counts():
    budget = budget_module.CompactAttemptBudget(0, {})
    error = budget_module.CompactAttemptExhausted(budget, "cached")
    assert {key: error.attempt_facts[key] for key in ("finish_reason", "completion_tokens", "content_chars")} == {
        "finish_reason": None, "completion_tokens": None, "content_chars": None}
    assert "reasoning_tokens" not in error.attempt_facts
