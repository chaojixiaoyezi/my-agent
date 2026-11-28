import json
import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core._tool_loop_service import _fit_native_ir_to_shared_budget
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.tool_ir import AssistantTurn, CompactionSummary, UserTurn
from agent_py_agent.agent.conversation import compact_request_budget as budget_module
from agent_py_agent.agent.conversation.auxiliary_model_call import AuxiliaryModelCallRequest
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_message_source import summary_source_message
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_archive.compact_semantic_summary import validate_handoff_candidate
from agent_py_agent.agent.prompting_parts.cache_layout import (
    CacheStructuredPrompt,
    prompt_cache_layout,
)
from agent_py_agent.agent.tooling.models import ToolModelSpec
from agent_py_agent.tests._tool_runtime_harness import runtime_snapshot_for_model_specs
from agent_py_agent.tests.test_compact_request_budget import segment_part
from agent_py_agent.tests.test_native_tool_ir_compact_and_orphan_sweep import (
    CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR,
    _native_agent,
    _params,
    _rec,
    _valid_live_handoff,
)


class _ReplayBackend:
    name = "anthropic_compatible"
    max_tokens = 128
    supports_provider_request_options = True
    supports_system_instructions = True

    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    def generate(self, prompt, **kwargs):
        self.requests.append((prompt, kwargs))
        reply = next(self.replies)
        if reply == "tool":
            return ModelResponse("", self.name, tool_use_blocks=[{"name": "read_file"}])
        if reply == "truncated":
            return ModelResponse("截断的正文内容", self.name, truncated=True, stop_reason="length")
        if reply == "invalid":
            return ModelResponse("缺少交接字段", self.name)
        if reply == "empty":
            return ModelResponse("", self.name)
        return ModelResponse(_valid_live_handoff("independent-replay"), self.name)


def _case(tmp_path, replies):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "local/main",
        "channel": "test",
        "channel_conversation_id": "compact-ladder",
    })
    agent = _native_agent(tmp_path)
    agent.backend = _ReplayBackend(replies)
    # 完整独立请求按实际文本编码计量，给序列化开销留余量并保持失败时的折叠压力。
    agent.config.model_context_window_tokens = 121_000
    agent.config.memory_compact_trigger_percent = 90
    agent.conversation_store = store
    agent.home_paths = SimpleNamespace(owner_compact_dir=tmp_path / "compact")
    spec = ToolModelSpec("read_file", "Read a file.", {"type": "object"})
    agent.tools.model_visible_specs = lambda **_kwargs: (spec,)
    params = replace(
        _params(),
        user_prompt="核对微步骤记录",
        tool_runtime_snapshot=runtime_snapshot_for_model_specs((spec,), run_id="run"),
        save=True,
        task_attributes={
            CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR: True,
            "conversation_thread_id": thread.thread_id,
        },
    )
    params.tool_ir_history.extend([UserTurn("核对微步骤记录"), CompactionSummary("上一代已核对来源。")])
    for index in range(150):
        _rec(agent, params, rnd=index + 1, idx=1, cid=f"step_{index}", body="已核对")
    for index, item in enumerate(params.tool_ir_history):
        if isinstance(item, AssistantTurn) and item.tool_calls:
            object.__setattr__(item, "text", f"step_{index}: " + "这是本轮核对的文字。" * 65)
    return agent, params, store, thread


def _stable_wire(request):
    prompt, kwargs = request
    layout = prompt_cache_layout(prompt)
    assert layout is not None
    return json.dumps([
        layout.stable_prefix, layout.stable_user_prefix, layout.canonical_user_turn,
        kwargs["request_options"].system_instruction, kwargs["tools"], kwargs["messages"],
    ], ensure_ascii=False, separators=(",", ":")).encode()


def _assert_surfaces(requests):
    assert len(requests) == 3
    first, repair, independent = requests
    assert first[1]["tool_choice"].mode == "auto"
    assert first[1]["tools"]
    assert repair[1]["tool_choice"].mode == "none"
    assert repair[1]["tool_choice"].reason == "compact_summary_only"
    assert _stable_wire(first) == _stable_wire(repair)
    assert independent[1]["tools"] == []
    assert independent[1]["tool_choice"].mode == "none"
    assert independent[1].get("messages") is None
    start, end, total, history = segment_part(independent[0])
    assert start == 0 and end == total
    assert json.loads(history) == [summary_source_message(item) for item in first[1]["messages"]]
    assert "上一代已核对来源。" in history
    assert "摘要规则：" in independent[0].partition("历史 JSON 连续片段结束")[2]
    assert prompt_cache_layout(independent[0]) is None


def replay_long_tool_turn(tmp_path, monkeypatch, caplog, replies, success):
    agent, params, store, thread = _case(tmp_path, replies)
    budget = budget_module.CompactAttemptBudget(3, {})
    monkeypatch.setattr(budget_module, "_new_compact_attempt_budget", lambda _agent: budget)
    caplog.set_level(logging.WARNING, logger=budget_module.__name__)
    caplog.set_level(logging.WARNING, logger="agent_py_agent.agent.agent_core.tool_ir_compact")
    prompt = CacheStructuredPrompt("稳定系统工作提示", "核对微步骤记录")
    original_ir = list(params.tool_ir_history)

    if success:
        assert _fit_native_ir_to_shared_budget(agent, params, prompt, force=True) > 0
        applied = store.threads.require(thread.thread_id)
        assert applied.compact_generation == 1 and applied.compact_checkpoint_id
        assert any(isinstance(item, CompactionSummary) and "independent-replay" in item.text
                   for item in params.tool_ir_history)
        assert not any(hasattr(record, "compact_attempt_facts") for record in caplog.records)
    else:
        with pytest.raises(ConversationCompactError) as caught:
            _fit_native_ir_to_shared_budget(agent, params, prompt, force=True)
        assert caught.value.code == "COMPACT_BUDGET_EXCEEDED"
        assert caught.value.__context__.code == "COMPACT_EMPTY_SUMMARY"
        applied = store.threads.require(thread.thread_id)
        assert applied.compact_generation == 0 and not applied.compact_checkpoint_id
        assert params.tool_ir_history == original_ir
        assert params.compact_degradation_stubs == {}
        budget_warnings = [record.compact_attempt_budget for record in caplog.records
                           if hasattr(record, "compact_attempt_budget")]
        assert len(budget_warnings) == 1
        assert budget_warnings[0]["remaining"] == 0
        stub_warnings = [record.compact_attempt_facts for record in caplog.records
                         if hasattr(record, "compact_attempt_facts")]
        assert len(stub_warnings) == 1
        assert stub_warnings[0]["estimated_tokens"] > stub_warnings[0]["target_tokens"]
        assert "截断的正文内容" not in caplog.text

    _assert_surfaces(agent.backend.requests)
    assert budget.remaining == 0 and budget.consumed_by_stage == {"cached": 1, "auxiliary": 2}
    return {
        "transcript_rounds": len([item for item in original_ir if isinstance(item, AssistantTurn) and item.tool_calls]),
        "compact_generation": applied.compact_generation,
        "checkpoint_installed": bool(applied.compact_checkpoint_id),
        "native_ir_summary_installed": success,
        "rollback_verified": not success,
        "attempts": budget.consumed_by_stage,
        "tool_choice_modes": [kwargs["tool_choice"].mode for _, kwargs in agent.backend.requests],
        "tool_counts": [len(kwargs["tools"]) for _, kwargs in agent.backend.requests],
        "terminal_warning_codes": [
            record.compact_error_code if hasattr(record, "compact_error_code")
            else record.compact_attempt_facts["error_code"]
            for record in caplog.records
            if hasattr(record, "compact_error_code") or hasattr(record, "compact_attempt_facts")
        ],
    }


@pytest.mark.parametrize(("replies", "success"), [
    (("tool", "truncated", "ok"), True),
    (("truncated", "truncated", "ok"), True),
    (("truncated", "truncated", "truncated"), False),
], ids=["tool-truncated-recovery", "truncated-final-slot", "all-fail"])
def test_long_tool_turn_summary_ladder(tmp_path, monkeypatch, caplog, replies, success):
    replay_long_tool_turn(tmp_path, monkeypatch, caplog, replies, success)


@pytest.mark.parametrize("reason", ["empty", "invalid"])
def test_cached_repair_is_text_only_with_unchanged_stable_bytes(reason):
    backend = _ReplayBackend((reason, "ok"))
    agent = SimpleNamespace(backend=backend, config=SimpleNamespace(model_context_window_tokens=10_000))
    request = AuxiliaryModelCallRequest(
        agent=agent,
        prompt=CacheStructuredPrompt("稳定前缀", "按六段输出交接", stable_user_prefix="稳定用户信息",
                                    canonical_user_turn="核对记录"),
        tools=[{"name": "read_file"}],
        messages=[{"role": "user", "content": "核对记录"}],
        system_instruction="系统规则",
        purpose="compact_live_tool_summary",
    )
    result = budget_module.generate_bounded_compact_response(
        request, handoff_validator=validate_handoff_candidate,
    )
    first, repair = backend.requests
    assert "independent-replay" in result.text
    assert first[1]["tool_choice"].mode == "auto"
    assert repair[1]["tool_choice"].mode == "none"
    assert _stable_wire(first) == _stable_wire(repair)
    assert request.token_budget is None and request.tool_choice is None
