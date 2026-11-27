"""LLM: 2026-11-27 60 路压测 item 4：背靠背「只思考截断」的失控生成保护。
现场：w23/w11 回合末尾连续 3 次只思考截断（每次约 50k token、25–32 分钟），降档只管紧邻下一次调用，
第 3 次恢复用户档位又失控一次，最后仍以 MODEL_RESPONSE_TRUNCATED 收口。
锁定：
- 背靠背第 2 次只思考截断不再续跑，按预算耗尽的同一终态收口，并写独立诊断（不混进降档 trace）；
- 中间隔着有正文的截断、工具调用或正常答复时计数清零，原有续跑与"下一次恢复用户档位"不变；
- 开关 model_truncation_thinking_downgrade=false 时行为与改动前完全一致（照常续跑）；
- vLLM 0.34 的 `reasoning` 字段 + chat_template 关思考：第 2 枪关思考，服务端仍只思考截断时第 2 枪即收口。
断言只读结构化事实与真实出站载荷，不解析思考内容；网络只替换传输层。
"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.agent_core import _tool_loop_service as loop
from agent_py_agent.agent.agent_core.runtime.loop_support import _tool_runtime_evidence
from agent_py_agent.agent.agent_core.tool_loop.response_decision import (
    _CONSECUTIVE_THINKING_ONLY_TRUNCATION_STOP_COUNT,
    _THINKING_ONLY_TRUNCATION_RESUME,
    _TRUNCATED_OUTPUT_RESUME,
    _TRUNCATED_OUTPUT_RESUME_COUNT,
    ToolLoopRepairCounters,
    ToolLoopResponseDecisionRequest,
    _no_tool_calls_decision,
    _with_thinking_only_streak_reset,
)
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.common.fast_dataclass import fast_replace
from agent_py_agent.tests.test_thinking_truncation_downgrade import _agent, _request
from agent_py_agent.tests.test_thinking_truncation_downgrade_wiring import (
    _provider_reply,
    _real_loop,
)

_STOP_KEY = "consecutive_thinking_only_truncation_stop"


# ---------------------------------------------------------------- 1. 裁决层：计数、收口与清零

# 函数用途: 验证首次只思考截断照常续跑并把连续计数记为 1。
def test_first_thinking_only_truncation_resumes_and_counts_streak() -> None:
    request, params = _request(text="")
    decision = _no_tool_calls_decision(request)

    assert decision.action == "continue"
    assert params.tool_context[-1] == _THINKING_ONLY_TRUNCATION_RESUME
    assert decision.counters.thinking_only_truncation_streak == 1
    assert decision.counters.truncated_output_repairs == 1
    assert _STOP_KEY not in params.live_archive_state


# 函数用途: 验证背靠背第 2 次只思考截断按预算耗尽的同一终态收口，不追加续跑指令、不再降档。
def test_back_to_back_thinking_only_truncation_stops_with_existing_terminal_contract() -> None:
    assert _CONSECUTIVE_THINKING_ONLY_TRUNCATION_STOP_COUNT == 2
    counters = ToolLoopRepairCounters(
        truncated_output_repairs=1, truncation_thinking_downgrades=1, thinking_only_truncation_streak=1,
    )
    request, params = _request(text="", counters=counters)
    decision = _no_tool_calls_decision(request)

    assert decision.action == "break"
    assert (decision.response.runtime_status, decision.response.runtime_reason, decision.response.runtime_source) == (
        "unfinished", "MODEL_RESPONSE_TRUNCATED", "tool_loop",
    )
    assert params.tool_context == [], "收口时不再回灌任何续跑指令"
    assert decision.counters.truncated_output_repairs == 1, "没有续跑，不消耗续跑预算"
    assert params.live_archive_state[_STOP_KEY] == {
        "streak": 2, "reasoning_level": "max", "truncated_output_repairs": 1,
    }
    assert "truncation_thinking_downgrade_trace" not in params.live_archive_state, "降档 trace 只记降档决策"


# 函数用途: 验证续跑预算先耗尽时沿原路径收口，不写连续失控诊断（两条收口原因可区分）。
def test_exhausted_resume_budget_keeps_original_path_without_stop_record() -> None:
    counters = ToolLoopRepairCounters(
        truncated_output_repairs=_TRUNCATED_OUTPUT_RESUME_COUNT, thinking_only_truncation_streak=1,
    )
    request, params = _request(text="", counters=counters)
    decision = _no_tool_calls_decision(request)

    assert decision.action == "break"
    assert decision.response.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert _STOP_KEY not in params.live_archive_state


# 函数用途: 验证有可见正文的截断不算无进展：入口先清零（与 tool_loop_response_decision 同序），再照原提示续跑。
def test_visible_text_truncation_is_progress_and_clears_streak() -> None:
    counters = ToolLoopRepairCounters(truncated_output_repairs=1, thinking_only_truncation_streak=1)
    request, params = _request(text="第一段正文", counters=counters)
    entry = _with_thinking_only_streak_reset(ToolLoopResponseDecisionRequest(
        agent=request.agent, params=params, response=request.response, counters=request.counters,
    ))
    decision = _no_tool_calls_decision(fast_replace(request, counters=entry.counters))

    assert decision.action == "continue"
    assert params.tool_context[-1] == _TRUNCATED_OUTPUT_RESUME
    assert decision.counters.thinking_only_truncation_streak == 0
    assert _STOP_KEY not in params.live_archive_state


# 函数用途: 验证开关关闭时背靠背只思考截断仍照原提示续跑（与改动前完全一致），不计数、不收口。
def test_switch_off_keeps_original_resume_for_back_to_back_thinking_only() -> None:
    counters = ToolLoopRepairCounters(truncated_output_repairs=1, thinking_only_truncation_streak=1)
    request, params = _request(text="", counters=counters, agent=_agent(downgrade=False))
    decision = _no_tool_calls_decision(request)

    assert decision.action == "continue"
    assert params.tool_context[-1] == _TRUNCATED_OUTPUT_RESUME
    assert _STOP_KEY not in params.live_archive_state
    assert _STOP_KEY not in _tool_runtime_evidence(None, None, None, params.live_archive_state, request.response)


# LLM: 入口清零只看结构化事实：只思考的长度截断保留计数；有正文的截断、工具调用响应、正常答复都清零，
#   且只改这一个计数字段。
# 函数用途: 验证入口按响应类型清零连续计数、保留其它计数。
@pytest.mark.parametrize("response,expected", [
    (ModelResponse(text="", backend="b", truncated=True, runtime_status="unfinished",
                   runtime_reason="MODEL_RESPONSE_TRUNCATED", runtime_source="model_provider"), 1),
    (ModelResponse(text="partial", backend="b", truncated=True, runtime_status="unfinished",
                   runtime_reason="MODEL_RESPONSE_TRUNCATED", runtime_source="model_provider"), 0),
    (ModelResponse(text="", backend="b", truncated=True, runtime_status="unfinished",
                   runtime_reason="MODEL_RESPONSE_TRUNCATED", runtime_source="model_provider",
                   truncated_tool_names=["write_file"]), 0),
    (ModelResponse(text="", backend="b", tool_use_blocks=[{"id": "c1", "name": "read_file", "input": {}}]), 0),
    (ModelResponse(text="done", backend="b"), 0),
])
def test_entry_resets_streak_unless_back_to_back_thinking_only(response, expected) -> None:
    counters = ToolLoopRepairCounters(truncated_output_repairs=1, truncated_write_repairs=1,
                                      thinking_only_truncation_streak=1)
    request = ToolLoopResponseDecisionRequest(agent=_agent(), params=None, response=response, counters=counters)
    updated = _with_thinking_only_streak_reset(request).counters

    assert updated.thinking_only_truncation_streak == expected
    assert (updated.truncated_output_repairs, updated.truncated_write_repairs) == (1, 1)


# ---------------------------------------------------------------- 2. 真实组包的工具循环

# LLM: 三种协议的真实后端：每一枪都是只思考截断时第 2 枪即收口（原来第 3 枪恢复用户档位再失控一次）。
# 函数用途: 验证真实组包下背靠背只思考截断只发两次调用并按原终态收口。
@pytest.mark.parametrize("protocol,control,level,expected", [
    ("openai_compatible", "effort", "max", ["max", "high"]),
    ("openai_responses", "effort", "high", ["high", "medium"]),
    ("anthropic_compatible", "budget", "high", [12288, 6144]),
])
def test_real_loop_back_to_back_runaway_sends_two_calls(monkeypatch, protocol, control, level, expected) -> None:
    agent, params, rows, _ = _real_loop(monkeypatch, protocol, options={"control": control, "level": level})
    result = loop.execute_tool_loop(agent, params)

    if protocol == "openai_responses":
        values = [row.get("reasoning", {}).get("effort") for row in rows]
    elif protocol == "anthropic_compatible":
        values = [row.get("thinking", {}).get("budget_tokens") for row in rows]
    else:
        values = [row.get("reasoning_effort") for row in rows]
    assert values == expected
    assert result.final_response.runtime_status == "unfinished"
    assert result.final_response.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert params.live_archive_state[_STOP_KEY]["streak"] == 2
    # 运行诊断按需投影收口事实，终态能区分"连续失控被截停"与"续跑预算用完"。
    diagnostics = _tool_runtime_evidence(None, None, None, params.live_archive_state, result.final_response)
    assert diagnostics[_STOP_KEY]["streak"] == 2
    assert params.executed_tools == []


# LLM: vLLM 0.34 把思考写在 `reasoning`（不是 reasoning_content），聊天模板开关只能开/关：第 2 枪必须带
#   chat_template_kwargs.enable_thinking=false；服务端仍只思考截断（忽略开关）时第 2 枪即收口，不发第 3 枪。
# 函数用途: 验证 chat_template 关思考与背靠背失控收口在真实 Chat 组包上的联动。
def test_vllm_reasoning_field_chat_template_runaway_stops_after_second_call(monkeypatch) -> None:
    reply = {"choices": [{"finish_reason": "length", "message": {"content": "", "reasoning": "loop " * 8}}]}
    agent, params, rows, _ = _real_loop(
        monkeypatch, "openai_compatible", options={"control": "chat_template", "script": [reply, reply, reply]},
    )
    result = loop.execute_tool_loop(agent, params)

    assert len(rows) == 2
    assert "chat_template_kwargs" not in rows[0]
    assert rows[1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert result.final_response.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    trace = params.live_archive_state["truncation_thinking_downgrade_trace"]
    assert [(row["to_level"], row["outcome"]) for row in trace] == [("off", "downgraded")]
    assert params.live_archive_state[_STOP_KEY]["streak"] == 2


# 函数用途: 验证 chat_template 关思考后模型给出正文时正常交付，失控保护不介入。
def test_vllm_chat_template_resume_with_thinking_off_delivers(monkeypatch) -> None:
    runaway = {"choices": [{"finish_reason": "length", "message": {"content": "", "reasoning": "loop " * 8}}]}
    done = {"choices": [{"finish_reason": "stop", "message": {"content": "finished"}}]}
    agent, params, rows, _ = _real_loop(
        monkeypatch, "openai_compatible", options={"control": "chat_template", "script": [runaway, done]},
    )
    result = loop.execute_tool_loop(agent, params)

    assert len(rows) == 2 and rows[1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert result.final_response.text == "finished"
    assert _STOP_KEY not in params.live_archive_state


# 函数用途: 验证中间隔着有正文的截断时不提前收口：第 3 枪恢复用户档位，预算耗尽才收口（原有续跑不变）。
def test_real_loop_interleaved_text_truncation_keeps_full_resume_budget(monkeypatch) -> None:
    script = [
        _provider_reply("openai_compatible", truncated=True),
        _provider_reply("openai_compatible", truncated=True, text="partial answer"),
        _provider_reply("openai_compatible", truncated=True),
    ]
    agent, params, rows, _ = _real_loop(monkeypatch, options={"script": script})
    result = loop.execute_tool_loop(agent, params)

    assert [row.get("reasoning_effort") for row in rows] == ["max", "high", "max"]
    assert result.final_response.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert _STOP_KEY not in params.live_archive_state
