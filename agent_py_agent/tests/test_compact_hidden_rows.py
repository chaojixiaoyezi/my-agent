"""模型看不到的行（宿主的系统提示、没送达的审计、正在让路的定时任务的半截记录）不能让会话压缩失败。

压缩来源和模型历史必须按同一条规则选行；对不上就会拒绝压缩，整个会话的后台随之停住，定时任务跟着停。
"""
from __future__ import annotations

from functools import partial

import pytest

from agent_py_agent.agent.backends.errors import ProviderContextWindowError
from agent_py_agent.agent.conversation import background_execution, compact
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.compact_summary_view import resolve_compact_summary_view
from agent_py_agent.agent.conversation.technical_continuation import mark_user_input_yield_parked
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.tests.test_background_compact_recovery import _background
from agent_py_agent.tests.test_gateway_model_adoption import actual_request
from agent_py_agent.tests.test_media_compact_preflight import prepare_seeded_gateway_history
from agent_py_agent.tests.test_subagent_compact_recovery import _http


def _row(store, thread_id, role, content, **metadata):
    return store.messages.append({"thread_id": thread_id, "role": role, "content": content, "metadata": metadata})


def _overflow_once(monkeypatch, backend):
    """第一次业务请求报上下文溢出，随后的摘要请求照常回答；返回分开记录的两类请求。"""
    business, summaries = [], []
    summarize, active = compact._summarize, []

    def marked(*args, **kwargs):
        active.append(True)
        try:
            return summarize(*args, **kwargs)
        finally:
            active.pop()

    def receive(wire, _number):
        (summaries if active else business).append(wire)
        if not active and len(business) == 1:
            raise ProviderContextWindowError("测试供应商上下文溢出")

    monkeypatch.setattr(compact, "_summarize", marked)
    _http(monkeypatch, backend=backend, on_business=receive)
    return business, summaries


def _covered(agent, store, thread_id):
    view = resolve_compact_summary_view(agent, store.threads.require(thread_id), THREAD_COMPACT_SCOPE)
    return frozenset(view.source_message_ids)


@pytest.mark.parametrize("hidden", ["system", "audit"])
@pytest.mark.parametrize("backend", ["anthropic_compatible", "openai_compatible"])
def test_background_compacts_a_conversation_with_rows_the_model_never_sees(tmp_path, monkeypatch, backend, hidden):
    agent, store, thread, request, execution, sink = _background(tmp_path, backend=backend, detached=False)
    seen = [row.message_id for row in store.messages.recent(thread.thread_id, limit=0)]
    extra = _row(store, thread.thread_id, "system", "HIDDEN-ROW", governance_review={"status": "approved"}) if hidden == "system" else (
        _row(store, thread.thread_id, "assistant", "HIDDEN-ROW", task_id="audit-1", reason="audit_finding",
             background_delivery_reason="audit"))
    seen.append(_row(store, thread.thread_id, "user", "后来又补充的要求" * 400, conversation_request_id="later").message_id)
    business, summaries = _overflow_once(monkeypatch, backend)

    result = background_execution.run_background_turn_with_compact(
        execution, thread, request, user_prompt="继续核对本轮资料", continuation_injection=[],
        proactive_delivery_available=False, activity_sink=sink,
    )

    assert result.runtime_status != "context_overflow" and len(business) == 2 and summaries
    assert store.threads.require(thread.thread_id).compact_generation == 1
    covered = _covered(agent, store, thread.thread_id)
    assert set(seen[:2]) <= covered and extra.message_id not in covered
    assert "HIDDEN-ROW" not in str(summaries)


def test_a_question_compacts_while_a_scheduled_run_is_parked_for_it(tmp_path, monkeypatch):
    fixture = actual_request(tmp_path, mode="disabled", tools=False, original_window=200_000)
    agent, store, tid = fixture.agent, fixture.agent.conversation_store, fixture.thread_id
    old = [_row(store, tid, "user" if index % 2 == 0 else "assistant", f"旧资料{index}" * 3000,
                conversation_request_id=f"old-{index}").message_id for index in range(2)]
    store.tasks.bind({"thread_id": tid, "task_id": "parked-run", "goal": "定时核对", "cancellation_scope": "shared"})
    parked = _row(store, tid, "assistant", "PARKED-HALF-DONE", task_id="parked-run", conversation_request_id="srun")
    old.append(_row(store, tid, "user", "再说一句" * 800, conversation_request_id="old-2").message_id)
    old.append(_row(store, tid, "assistant", "好的" * 800, conversation_request_id="old-2").message_id)
    assert mark_user_input_yield_parked(store, tid, "parked-run")
    prepare_seeded_gateway_history(store, tid)
    business, summaries = _overflow_once(monkeypatch, "anthropic_compatible")

    result = partial(request_execution._run_gateway_ask, fixture.context)()

    assert result is not None and len(business) == 2 and summaries
    assert store.threads.require(tid).compact_generation == 1
    covered = _covered(agent, store, tid)
    assert set(old[:2]) <= covered and parked.message_id not in covered
    assert "PARKED-HALF-DONE" not in str(summaries) + str(business)
