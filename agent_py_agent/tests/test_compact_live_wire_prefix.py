"""走原生主请求与 live 摘要真实组包；仅替代最后的 HTTP，不把字节相等说成服务端命中。"""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256

import pytest

from agent_py_agent.agent.agent_core import _tool_loop_service as service
from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.agent_core.native_tool_protocol import resolve_native_tools
from agent_py_agent.agent.backends import ProviderRequestOptions
from agent_py_agent.agent.backends.cache_diagnostics import (
    compare_request_surfaces,
    request_surface,
)
from agent_py_agent.agent.backends.gateway_helpers import gateway_request_body as _wire
from agent_py_agent.agent.backends.output_limits import compact_summary_output_reserve_tokens
from agent_py_agent.agent.backends.tool_ir import AssistantTurn, UserTurn
from agent_py_agent.agent.conversation.input_media import import_input_media_bytes
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_archive.compact_semantic_summary import (
    _live_summary_prompt,
    is_live_semantic_handoff,
    summarize_live_tool_history,
)
from agent_py_agent.agent.model_guidance import provider_system_instruction
from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_history_call,
    canonical_history_result,
)
from agent_py_agent.tests.test_f7_request_surface_contract import PNG, _image_bytes
from agent_py_agent.tests.test_native_tool_ir_compact_and_orphan_sweep import (
    _params,
    _valid_live_handoff,
)


def _fixture(tmp_path, *, window=200_000, cap=4096, level="low"):
    config = AgentConfig(
        model_backend="openai_compatible", api_base="https://fixture.invalid/v1", model_name="synthetic-chat",
        api_key="synthetic-no-network", stream_enabled=False, model_input_modalities=["text", "image"],
        model_reasoning_control="chat_template", memory_compact_reasoning_level=level,
        model_context_window_tokens=window, max_tokens=32_000, memory_compact_summary_max_output_tokens=cap,
        my_agent_home=str(tmp_path / "home"), prompt_files=[],
    )
    agent = SimpleAgent(config, tmp_path)
    sent = []

    def receive(_path, payload, _headers, **_options):
        sent.append(deepcopy(payload))
        return {"choices": [{"message": {"content": _valid_live_handoff()}, "finish_reason": "stop"}]}

    agent.backend.request_json = receive
    allowed = ["read_file"]
    params = replace(_params(), allowed_tools=allowed, tool_runtime_snapshot=agent.tools.runtime_snapshot(
        allowed_tools=allowed), task_attributes={"conversation_thread_id": "synthetic-thread"})
    params.provider_history_messages.extend([
        {"role": "user", "content": "prior"}, {"role": "assistant", "content": "answer"},
    ])
    ref = import_input_media_bytes(PNG, tmp_path / "images")
    params.tool_ir_history.append(UserTurn("start", media=(ref,)))
    for index in range(2):
        call = canonical_history_call("read_file", {"path": f"{index}.txt"}, call_id=f"call-{index}")
        params.tool_ir_history.extend([AssistantTurn(text="check", tool_calls=[call]),
                                       canonical_history_result(call, "observed")])
    return agent, params, sent, ref


def _capture(agent, params, prompt, *, precomputed=False):
    # 主模型会物化指引与动态事实；使用独立回合容器，复现同一预检快照，不借主请求的副作用。
    parent = replace(params, tool_ir_history=list(params.tool_ir_history),
                     live_archive_state=deepcopy(params.live_archive_state))
    prepared = generation._materialize_native_prompt_facts(generation.ModelGenerateParams(agent, parent, prompt, 2))
    agent.backend.generate(
        prepared.prompt, tools=resolve_native_tools(agent, parent),
        messages=generation._native_provider_messages(agent, parent),
        request_options=ProviderRequestOptions(system_instruction=provider_system_instruction(agent.backend)),
    )
    history = deepcopy(params.tool_ir_history)
    request = service._native_live_summary_request(
        agent, params, history, previous_summary="", provider_prompt=prompt, provider_outcome=[],
        interrupt_check=lambda: False, precomputed=precomputed,
    )
    assert is_live_semantic_handoff(summarize_live_tool_history(request))
    assert params.tool_ir_history == history and "_forwarded_runtime_guidance" not in params.live_archive_state


@pytest.mark.parametrize("tail", ["facts", "guidance", "user", "image", "tool"])
def test_live_summary_is_one_exact_append(tmp_path, tail):
    agent, params, sent, ref = _fixture(tmp_path)
    if tail in {"user", "image"}:
        params.tool_ir_history.append(UserTurn("steer", media=(ref,) if tail == "image" else ()))
    if tail == "guidance":
        params.tool_context.append("runtime note")
    sections = (("host.a", "one"), ("host.b", "two")) if tail == "facts" else ()
    prompt = CacheStructuredPrompt("stable", stable_user_prefix="snapshot", volatile_sections=sections)
    _capture(agent, params, prompt, precomputed=tail == "facts")
    parent, summary = sent
    assert parent["tools"] and _wire(parent["tools"]) == _wire(summary["tools"])
    assert parent["tool_choice"] == summary["tool_choice"] == "auto"
    assert list(_image_bytes(parent)) == list(_image_bytes(summary)) == [PNG] * (2 if tail == "image" else 1)
    messages = parent["messages"]
    expected = [*messages, {"role": "user", "content": _live_summary_prompt()}]
    assert sha256(_wire(expected)).digest() == sha256(_wire(summary["messages"])).digest()
    diagnostic = compare_request_surfaces(request_surface(parent, "chat"),
        request_surface(summary, "chat", extra_checkpoint_positions=(len(messages),)))
    assert diagnostic["shared_message_prefix"] == len(messages)
    assert "history_appended" in diagnostic["changes"]


@pytest.mark.parametrize("cap,level,expected", [(4096, "low", 4096), (16384, "low", 16384),
                                                (0, "low", 32000), (65536, "low", 32000), (4096, "auto", 32000)])
def test_chat_template_cap_matches_frozen_budget_and_does_not_change_parent(tmp_path, cap, level, expected):
    agent, params, sent, _ = _fixture(tmp_path, cap=cap, level=level)
    _capture(agent, params, CacheStructuredPrompt("stable"))
    parent, summary = sent
    assert parent["max_tokens"] == agent.backend.max_tokens == 32_000
    if level == "low":
        assert summary["chat_template_kwargs"] == {"enable_thinking": False}
    assert compact_summary_output_reserve_tokens(agent) == summary["max_tokens"] == expected
    record = agent._model_call_ledger.records()[-1]
    assert record.metadata["purpose"] == "compact_live_tool_summary"
    assert record.output_tokens_estimate == expected
