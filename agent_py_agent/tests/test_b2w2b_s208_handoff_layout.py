# LLM: #208 决策 1 回归（可交付子集）：块 2 七章节结构化交接摘要按章节与上一代已验证摘要增量合并、被取代约束标注而不删除；
#   块 3 原话备份限在 2K–4K 带内；再压缩只把新退休片段与上一代摘要交给摘要模型。真实 Store/提交链，摘要后端为本地替身。
# 模块用途: 钉住压缩后交接摘要的章节协议、增量合并请求形状与块 3 原话备份预算。
from __future__ import annotations

from agent_py_agent.agent.conversation.compact import (
    COMPACT_HANDOFF_SECTIONS,
    ConversationCompactOptions,
    _conversation_summary_instruction,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_landmarks import landmark_options
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.tests.test_gateway_conversation_compact import (
    _agent,
    _context,
    _request,
    _SummaryBackend,
)

_SECTIONS = ("'User requirements'", "'Key files'", "'Verified results'", "'Errors and side effects'",
             "'Pending user requests'", "'Current work'", "'Next step'")


# 函数用途: 交接摘要指令按固定顺序要求七个章节，并要求按章节增量合并、被取代项标注 superseded 而不删除、不重跑已提交副作用。
def test_handoff_instruction_requires_seven_sections_in_order_and_incremental_merge():
    instruction = _conversation_summary_instruction({}, custom_instructions="", cache_safe=True)
    positions = [instruction.index(name) for name in _SECTIONS]
    assert positions == sorted(positions) and len(COMPACT_HANDOFF_SECTIONS) >= len(_SECTIONS)
    assert "exactly these seven sections" in instruction
    assert "merge it with the new segment section by section" in instruction
    assert "mark items the new segment superseded as superseded" in instruction
    assert "never re-run a side effect the evidence shows already committed" in instruction


# 函数用途: 块 3 原话备份预算：生产 500K 档默认上限落在 2K–4K 带的上沿；窗口更小时按窗口 10% 收缩；0 仍关闭。
def test_landmark_budget_defaults_into_block3_band_on_the_production_profile():
    config = AgentConfig()
    assert config.compact_landmark_max_tokens == 4_000
    agent = type("A", (), {"config": config, "backend": None, "tools": None})()
    config.model_context_window_tokens = 500_000
    assert 2_000 <= landmark_options(agent).landmark_budget_tokens <= 4_000


# 函数用途: 再压缩只把“上一代已验证摘要 + 新退休片段”交给摘要模型：第二次请求带第一次摘要，且不再带已退休的旧原文。
def test_second_compaction_merges_prior_summary_with_only_the_newly_retired_span(tmp_path):
    agent = _agent(tmp_path, context_tokens=200_000)
    context = _context(agent, _request(), "create", "start")
    store = agent.conversation_store
    backend = _SummaryBackend()
    agent.backend = backend
    for index in range(6):
        for role in ("user", "assistant"):
            store.messages.append({"thread_id": context.thread_id, "role": role,
                                   "content": f"旧段{index}{role}标记-" + "材料" * 2_000})
    first = prepare_conversation_context(agent, store, store.threads.require(context.thread_id),
                                         options=ConversationCompactOptions(force=True))
    assert first.compacted and first.thread.summary
    for index in range(6):
        for role in ("user", "assistant"):
            store.messages.append({"thread_id": context.thread_id, "role": role,
                                   "content": f"新段{index}{role}标记-" + "材料" * 2_000})
    second = prepare_conversation_context(agent, store, store.threads.require(context.thread_id),
                                          options=ConversationCompactOptions(force=True))
    assert second.compacted and second.thread.compact_generation == 2
    request = backend.prompts[-1]
    assert first.thread.summary.split("\n", 1)[0] in request
    assert "新段0user标记" in request and "旧段0user标记" not in request
    assert "exactly these seven sections" in request
