"""LLM: vLLM / Qwen3 思考字段与聊天模板开关的合同单测（2026-11-27 60 路压测 P1-2）。

真机证据（vllm_reasoning_proof.json，vLLM 0.34 + Qwen3.6）：非流式 message 与流式 delta 只有 ``reasoning``，
没有 ``reasoning_content``；``chat_template_kwargs: {"enable_thinking": false}`` 时正文为 "OK"、reasoning_tokens 为 0。
旧解析只认 reasoning_content，思考被静默丢弃：只思考的回复被当成空回复，压缩摘要 27 次 EMPTY。

规则：
- 两个字段名都认，第一个非空字符串胜出（旧名优先）；任一字段出现即算"返回了思考字段"。
- 只有档案显式声明 reasoning_control=chat_template 的 OpenAI 兼容模型才发 chat_template_kwargs；
  不按主机名或模型名猜，其它控制方式的载荷逐字节不变。
- 压缩类辅助调用对 chat_template 模型关闭思考；只思考截断的降档对它降到 off。
"""

from __future__ import annotations

import json
import types
from copy import deepcopy
from dataclasses import replace

import pytest

from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.backends.base import BackendOptions, ProviderRequestOptions
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.backends.reasoning_control import (
    ReasoningPayloadLimits,
    compact_reasoning_target,
    describe_reasoning_effect,
    effective_reasoning_wire_fields,
    reasoning_request_values,
    resolved_reasoning_control,
)
from agent_py_agent.agent.backends.stream_parsers import openai_reasoning_field
from agent_py_agent.agent.conversation.auxiliary_model_call import (
    AuxiliaryModelCallRequest,
    generate_auxiliary_model_response,
)
from agent_py_agent.agent.settings.config import AgentConfig

_THINKING = "Here's a thinking process:\n\n1. Analyze the request.\n"
_OPTIONS = BackendOptions(
    api_base="https://vllm.example/v1",
    api_key="key",
    model_name="AEON-7/Qwen3.6-35B-A3B-heretic-NVFP4",
    max_tokens=1024,
    stream_enabled=False,
    reasoning_control="chat_template",
)
_TOOLS = [{
    "name": "read_file",
    "description": "读取文件",
    "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
}]


# ---------------------------------------------------------------- 1. 字段名兼容


# LLM: 只读结构化字段名；两个都在时取第一个非空字符串，null/空串只算"出现过"。
# 函数用途: 锁住 reasoning / reasoning_content 的取值优先级与存在性语义。
@pytest.mark.parametrize(("container", "expected"), [
    ({"reasoning": "新名"}, (True, "新名")),
    ({"reasoning_content": "旧名"}, (True, "旧名")),
    ({"reasoning_content": "旧名", "reasoning": "新名"}, (True, "旧名")),
    ({"reasoning_content": "", "reasoning": "新名"}, (True, "新名")),
    ({"reasoning_content": None, "reasoning": None}, (True, None)),
    ({"reasoning": 7}, (True, None)),
    ({"content": "正文"}, (False, None)),
])
def test_openai_reasoning_field_accepts_both_names(container, expected):
    assert openai_reasoning_field(container) == expected


# LLM: 用压测现场的非流式形态（content=null + reasoning）：思考必须进历史块，不能再被当成空回复。
# 函数用途: 验证非流式 vLLM 0.34 只思考回复保留思考块、形态记 reasoning_only。
def test_non_stream_vllm_reasoning_only_reply_keeps_thinking():
    backend = OpenAICompatibleBackend(_OPTIONS)
    backend.request_json = lambda *_: {
        "choices": [{"message": {"role": "assistant", "content": None, "reasoning": _THINKING},
                     "finish_reason": "length"}],
        "usage": {"prompt_tokens": 17, "completion_tokens": 64},
    }
    response = backend.generate("Reply with OK only.")
    assert response.text == ""
    assert {"type": "thinking", "thinking": _THINKING} in response.assistant_content_blocks
    assert response.model_call_diagnostic["response_shape"] in {"reasoning_only", "stream_incomplete"}


# LLM: 带工具请求时只思考的回复以前会被判 MODEL_EMPTY_RESPONSE 抛错；认出 reasoning 后应返回思考块交给工具循环。
# 函数用途: 验证流式与非流式的 vLLM 只思考回复在带工具请求下不再抛空响应错误。
@pytest.mark.parametrize("stream", [False, True])
def test_vllm_reasoning_only_reply_with_tools_is_not_empty(stream):
    backend = OpenAICompatibleBackend(replace(_OPTIONS, stream_enabled=stream))

    def events(*_args):
        yield json.dumps({"choices": [{"delta": {"role": "assistant", "content": ""}}]})
        for piece in ("Here", "'s", " a", " thinking"):
            yield json.dumps({"choices": [{"delta": {"reasoning": piece}}]})
        yield json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        yield "[DONE]"

    backend.request_stream = events
    backend.request_json = lambda *_: {
        "choices": [{"message": {"content": None, "reasoning": "Here's a thinking"}, "finish_reason": "stop"}],
    }
    response = backend.generate("任务", tools=_TOOLS)
    assert response.text == ""
    assert response.tool_use_blocks == []
    assert response.assistant_content_blocks == [{"type": "thinking", "thinking": "Here's a thinking"}]
    assert response.model_call_diagnostic["response_shape"] == "reasoning_only"


# LLM: 流式 delta 的思考与正文必须分路：思考走 on_thinking_delta，正文只含 content。
# 函数用途: 验证流式 reasoning 增量进入思考观察器且不混进正文。
def test_stream_reasoning_deltas_reach_thinking_observer():
    backend = OpenAICompatibleBackend(replace(_OPTIONS, stream_enabled=True))
    thinking, chunks = [], []

    def events(*_args, **_kwargs):
        yield json.dumps({"choices": [{"delta": {"reasoning": "先想"}}]})
        yield json.dumps({"choices": [{"delta": {"reasoning": "一下"}}]})
        yield json.dumps({"choices": [{"delta": {"content": "OK"}}]})
        yield json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        yield "[DONE]"

    backend.request_stream = events
    backend.request_stream_iter = events
    response = backend.generate("任务", on_chunk=chunks.append, on_thinking_delta=thinking.append)
    assert response.text == "OK"
    assert "".join(thinking) == "先想一下"
    assert "".join(chunks) == "OK"
    assert response.assistant_content_blocks[0] == {"type": "thinking", "thinking": "先想一下"}


# ---------------------------------------------------------------- 2. 聊天模板开关


# LLM: 只截获出站载荷，不联网；返回带正文的终态。
# 函数用途: 发一次请求并返回真实序列化的载荷。
def _payload(backend, **options):
    captured = []

    def request_json(_path, payload, _headers, **_kwargs):
        captured.append(deepcopy(payload))
        return {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}

    backend.request_json = request_json
    backend.generate("任务", request_options=ProviderRequestOptions(**options))
    return captured[-1]


# LLM: 关闭思考只在 chat_template 声明下写 chat_template_kwargs；开启时不发任何字段，交模板默认。
# 函数用途: 验证 chat_template 模型关/开思考时的真实载荷。
def test_chat_template_thinking_disabled_writes_template_kwargs():
    backend = OpenAICompatibleBackend(_OPTIONS)
    disabled = _payload(backend, thinking_disabled=True)
    assert disabled["chat_template_kwargs"] == {"enable_thinking": False}
    assert "thinking" not in disabled
    assert "reasoning_effort" not in disabled
    enabled = _payload(backend, thinking_disabled=False)
    assert "chat_template_kwargs" not in enabled


# LLM: 其它控制方式（含未声明的 auto→none）关闭思考时绝不发 chat_template_kwargs，原载荷不变。
# 函数用途: 验证非 chat_template 声明的模型不会被误加聊天模板字段。
@pytest.mark.parametrize("control", ["none", "effort", "budget"])
def test_other_controls_never_send_template_kwargs(control):
    backend = OpenAICompatibleBackend(replace(_OPTIONS, reasoning_control=control))
    assert "chat_template_kwargs" not in _payload(backend, thinking_disabled=True)


# LLM: 聊天模板开关只存在于 OpenAI 兼容 Chat 协议；在 Anthropic/Responses 上声明按不支持处理。
# 函数用途: 验证 resolved_reasoning_control 对非 OpenAI 协议把 chat_template 解析成 none。
@pytest.mark.parametrize(("backend_name", "expected"), [
    ("openai_compatible", "chat_template"),
    ("anthropic_compatible", "none"),
    ("openai_responses", "none"),
])
def test_chat_template_resolves_only_on_openai_chat(backend_name, expected):
    assert resolved_reasoning_control("chat_template", "https://vllm.example/v1", backend_name) == expected


# LLM: 档位换算：off 与强制工具关闭思考；强度档位不发档位字符串（模板只认开/关）。
# 函数用途: 验证 chat_template 下 reasoning_request_values 与出站字段投影。
def test_chat_template_level_mapping_is_on_off_only():
    assert reasoning_request_values("off", "chat_template", forced=False) == (True, "")
    assert reasoning_request_values("max", "chat_template", forced=False) == (False, "")
    assert reasoning_request_values("max", "chat_template", forced=True) == (True, "")
    assert reasoning_request_values("auto", "chat_template", forced=False) == (False, "")
    limits = ReasoningPayloadLimits(1024, ())
    assert effective_reasoning_wire_fields("chat_template", "off", "openai", limits) == {
        "chat_template_kwargs": {"enable_thinking": False}}
    assert effective_reasoning_wire_fields("chat_template", "high", "openai", limits) == {}
    assert "chat_template_kwargs" in describe_reasoning_effect("off", "chat_template")
    assert "只支持开/关" in describe_reasoning_effect("high", "chat_template")


# LLM: 档案校验与 OpenAI 兼容声明一致：其它协议显式声明 chat_template 要被拒绝而不是静默无效。
# 函数用途: 验证模型档案字段校验接受 OpenAI 兼容声明、拒绝 Anthropic 兼容声明。
def test_profile_validation_rejects_chat_template_off_openai():
    from agent_py_agent.agent.settings.model_provider_schema import (
        ModelProfileError,
        _reasoning_control_field,
    )

    assert _reasoning_control_field(
        {"reasoning_control": "chat_template", "model_backend": "openai_compatible"}, "generation",
    ) == {"reasoning_control": "chat_template"}
    with pytest.raises(ModelProfileError):
        _reasoning_control_field(
            {"reasoning_control": "chat_template", "model_backend": "anthropic_compatible"}, "generation",
        )


# ---------------------------------------------------------------- 3. 压缩辅助调用


# LLM: 真实后端序列化 + 只暴露一个线程档位的假存储；不联网。
# 函数用途: 构造声明 chat_template 的 OpenAI 兼容后端与线程宿主。
def _compact_host(*, level="auto", compact_level="low", control="chat_template"):
    config = AgentConfig(
        model_backend="openai_compatible",
        model_name="qwen3",
        api_base="https://vllm.example/v1",
        api_key="fake",
        stream_enabled=False,
        model_reasoning_control=control,
        memory_compact_reasoning_level=compact_level,
    )
    backend = get_backend("openai_compatible", config)
    thread = types.SimpleNamespace(reasoning_effort=level)
    agent = types.SimpleNamespace(
        backend=backend,
        config=config,
        conversation_store=types.SimpleNamespace(
            threads=types.SimpleNamespace(load=lambda requested: thread if requested == "thread-q" else None)
        ),
    )
    payloads = []

    def request_json(_path, payload, _headers, **_kwargs):
        payloads.append(deepcopy(payload))
        return {"choices": [{"message": {"content": "summary"}, "finish_reason": "stop"}]}

    backend.request_json = request_json
    return agent, payloads


# 函数用途: 发一次指定目的的辅助调用，返回出站载荷。
def _aux_payload(agent, payloads, purpose):
    generate_auxiliary_model_response(AuxiliaryModelCallRequest(
        agent=agent, prompt="compact", request_id=f"req-{purpose}", thread_id="thread-q", purpose=purpose,
    ))
    return payloads[-1]


# LLM: 压缩摘要对只能开/关的模型关闭思考；非压缩目的保持会话设置。
# 函数用途: 验证 chat_template 模型的压缩请求带关闭思考字段，其它辅助请求不带。
@pytest.mark.parametrize("level", ["auto", "high", "max"])
def test_compact_summary_disables_thinking_for_chat_template(level):
    agent, payloads = _compact_host(level=level)
    compact = _aux_payload(agent, payloads, "conversation_compact_summary")
    assert compact["chat_template_kwargs"] == {"enable_thinking": False}
    other = _aux_payload(agent, payloads, "workflow_analysis")
    assert "chat_template_kwargs" not in other


# LLM: memory_compact_reasoning_level 留空/auto/off 表示不降档，与其它控制方式同一口径；未声明 chat_template 不受影响。
# 函数用途: 验证关闭降档配置或其它控制方式时压缩请求不带聊天模板字段。
@pytest.mark.parametrize(("compact_level", "control"), [("auto", "chat_template"), ("", "chat_template"),
                                                        ("low", "auto"), ("low", "none")])
def test_compact_toggle_respects_config_and_declaration(compact_level, control):
    agent, payloads = _compact_host(compact_level=compact_level, control=control)
    assert "chat_template_kwargs" not in _aux_payload(agent, payloads, "conversation_compact_summary")


# LLM: 会话已关闭思考（off）时压缩也保持关闭，字段只出现一次。
# 函数用途: 验证会话 off 档位下压缩请求仍是关闭思考。
def test_compact_keeps_session_off():
    agent, payloads = _compact_host(level="off")
    assert _aux_payload(agent, payloads, "conversation_compact_summary")["chat_template_kwargs"] == {
        "enable_thinking": False}


# LLM: 降档目标表：只能开/关的模型在 OpenAI 兼容协议上目标为 off，其它协议不可用。
# 函数用途: 验证 compact_reasoning_target 对 chat_template 的结构化裁决。
def test_compact_reasoning_target_for_chat_template():
    backend = types.SimpleNamespace(supports_provider_request_options=True, name="openai_compatible",
                                    reasoning_control="chat_template", reasoning_levels=())
    assert compact_reasoning_target(backend, "low", 4096) == ("off", "")
    assert compact_reasoning_target(backend, "auto", 4096) == ("", "downshift_disabled")
    backend.name = "anthropic_compatible"
    assert compact_reasoning_target(backend, "low", 4096) == ("", "downshift_unavailable")


# ---------------------------------------------------------------- 4. 只思考截断降档


# LLM: 只思考被输出上限截断时，chat_template 模型的紧邻下一次调用降到 off，并真的改变出站字段。
# 函数用途: 验证截断降档对 chat_template 落到 off，且下一次请求的思考选项为关闭。
def test_thinking_only_truncation_downgrades_chat_template_to_off():
    from agent_py_agent.agent.agent_core.tool_loop.response_decision import (
        ToolLoopRepairCounters,
        _no_tool_calls_decision,
        _NoToolCallsRequest,
    )
    from agent_py_agent.agent.backends import ModelResponse
    from agent_py_agent.agent.settings.reasoning_effort import (
        next_call_reasoning_level,
        request_reasoning_options,
    )

    backend = types.SimpleNamespace(reasoning_control="chat_template", name="openai_compatible",
                                    supports_provider_request_options=True, reasoning_levels=())
    agent = types.SimpleNamespace(
        config=types.SimpleNamespace(enable_tools=True, model_reasoning_effort="auto",
                                     model_truncation_thinking_downgrade=True, model_backend="openai_compatible",
                                     max_tokens=1024),
        backend=backend,
    )
    params = types.SimpleNamespace(context_scope="task_local", task_attributes={}, live_archive_state={},
                                   tool_context=[], executed_tools=[])
    response = ModelResponse(text="", backend="openai_compatible", truncated=True, runtime_status="unfinished",
                             runtime_reason="MODEL_RESPONSE_TRUNCATED", runtime_source="model_provider")
    decision = _no_tool_calls_decision(_NoToolCallsRequest(
        agent=agent, params=params, response=response, counters=ToolLoopRepairCounters(), has_protected_marker=False,
    ))
    assert decision.action == "continue"
    assert decision.counters.truncation_thinking_downgrades == 1
    assert next_call_reasoning_level(params) == "off"
    assert params.live_archive_state["truncation_thinking_downgrade_trace"] == [
        {"from_level": "auto", "to_level": "off", "outcome": "downgraded"}
    ]
    assert request_reasoning_options(agent, params, backend, forced=False) == (False, "")
    # 覆盖绑定武装序号：宿主开始下一次模型生成（序号 +1）后才生效，下一次请求关闭思考。
    params.live_archive_state["_model_turn_sequence"] = 1
    assert request_reasoning_options(agent, params, backend, forced=False) == (True, "")
