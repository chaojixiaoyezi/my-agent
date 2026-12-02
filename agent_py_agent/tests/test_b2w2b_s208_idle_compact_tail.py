# LLM: #208 决策 2 回归：闲置自动压缩保持开启，且与普通阈值压缩走同一保留近期完整回合的分区策略（不再带 force 清空尾部）。
#   真实 Store、摘要提交链与闲置维护入口；摘要后端为本地替身，不发真实模型请求。
# 模块用途: 钉住闲置压缩保留近期完整回合、落在与阈值压缩相同的体积带内。
from __future__ import annotations

from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    inspect_conversation_context,
    prepare_conversation_context,
)
from agent_py_agent.agent.gateway_parts import compact_operations as idle
from agent_py_agent.tests.test_gateway_conversation_compact import (
    _agent,
    _context,
    _request,
    _SummaryBackend,
)

# 每条消息的正文重复次数：单个完整回合约 2,800 token，近期尾部预算（触发线 10%、上限 20,000）能装下 2 个以上完整回合。
_PARAGRAPH_REPEAT_COUNT = 200
_TURN_COUNT = 40


# 函数用途: 建一个同形会话：多轮完整问答使原始计量越过普通触发线，并登记一次用户活动作为闲置基线。
def _seeded(tmp_path, name):
    agent = _agent(tmp_path / name, context_tokens=400_000)
    context = _context(agent, _request(f"ou_{name}"), f"create-{name}", "start")
    store = agent.conversation_store
    for index in range(_TURN_COUNT):
        for role in ("user", "assistant"):
            store.messages.append({"thread_id": context.thread_id, "role": role,
                                   "content": f"第{index}轮{role}：" + "核对证据段落。" * _PARAGRAPH_REPEAT_COUNT})
    row = store.threads.record_user_activity(context.thread_id, now=100.0)
    agent.backend = _SummaryBackend()
    return agent, store, row


# 函数用途: 读出压缩游标之后仍以原文发送的消息（角色与正文）。
def _retained(store, thread):
    rows, errors = store.messages.after_compact_report(store.threads.require(thread.thread_id))
    assert not errors
    return [(row.role, row.content) for row in rows]


# 函数用途: 在闲置维护同一模型/压缩策略作用域内计量或执行阈值压缩（与运行中回合按会话所选模型取策略一致）。
def _in_thread_scope(agent, row, action):
    with idle.selected_model_scope(agent, thread_id=row.thread_id, active=False, initialize_thread=False), \
            idle.compact_policy_scope(agent, row):
        return action()


# 函数用途: 闲置压缩与阈值压缩处理同一历史：都保留同一段近期完整回合（含最后一轮），压后计量相同且低于触发线。
def test_idle_compact_keeps_recent_complete_turns_in_threshold_size_band(tmp_path):
    idle_agent, idle_store, idle_row = _seeded(tmp_path, "idle")
    usage = _in_thread_scope(idle_agent, idle_row,
                             lambda: inspect_conversation_context(idle_agent, idle_store, idle_row))
    assert usage.projected_tokens >= usage.trigger_tokens  # 同一历史足以触发普通阈值压缩
    outcome = idle.maybe_auto_compact_idle_session(idle_agent, idle_store, idle_row, now=100.0 + 7_300.0)
    assert outcome["compacted"] is True, outcome

    threshold_agent, threshold_store, threshold_row = _seeded(tmp_path, "threshold")
    result = _in_thread_scope(threshold_agent, threshold_row, lambda: prepare_conversation_context(
        threshold_agent, threshold_store, threshold_row, options=ConversationCompactOptions()))
    assert result.compacted

    idle_tail = _retained(idle_store, idle_row)
    threshold_tail = _retained(threshold_store, threshold_row)
    assert idle_tail == threshold_tail
    assert len(idle_tail) >= 4 and idle_tail[-2][0] == "user" and idle_tail[-1][0] == "assistant"
    assert idle_tail[-1][1].startswith(f"第{_TURN_COUNT - 1}轮assistant")
    idle_after = _in_thread_scope(idle_agent, idle_row, lambda: inspect_conversation_context(
        idle_agent, idle_store, idle_store.threads.require(idle_row.thread_id)))
    threshold_after = _in_thread_scope(threshold_agent, threshold_row, lambda: inspect_conversation_context(
        threshold_agent, threshold_store, threshold_store.threads.require(threshold_row.thread_id)))
    # 同一体积带：两者只差会话身份等元数据的几个 token（容差 1%），且都回到触发线以下。
    assert abs(idle_after.projected_tokens - threshold_after.projected_tokens) * 100 <= threshold_after.projected_tokens
    assert max(idle_after.projected_tokens, threshold_after.projected_tokens) < usage.trigger_tokens
