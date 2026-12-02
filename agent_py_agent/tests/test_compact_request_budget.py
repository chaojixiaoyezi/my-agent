import json
import re
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.errors import (
    ProviderContextWindowError,
    ProviderQuotaExhaustedError,
    ProviderRequestRejectedError,
    ProviderTransientError,
)
from agent_py_agent.agent.backends.message_adapter import AnthropicMessageAdapter
from agent_py_agent.agent.backends.tool_ir import AssistantTurn, UserTurn
from agent_py_agent.agent.conversation import compact_request_budget as budget_module
from agent_py_agent.agent.conversation.auxiliary_model_call import AuxiliaryModelCallRequest
from agent_py_agent.agent.conversation.compact_guard import (
    ConversationCompactError,
    split_recent_complete_turns,
)
from agent_py_agent.agent.conversation.compact_message_source import CompactMessageSource
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.conversation.native_history import canonical_native_messages_envelope
from agent_py_agent.agent.memory_archive.compact_semantic_summary import (
    LiveToolHistorySummaryRequest,
    summarize_live_tool_history,
)
from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_history_call,
    canonical_history_result,
)


# LLM: Fake requests have an explicit small model window and no live credential or persistence.
# 函数用途: 构造大窗口切小窗口的确定性边界，验证每个源字符均进入摘要而不发网络请求。
def _request(text: str) -> AuxiliaryModelCallRequest:
    agent = SimpleNamespace(
        backend=SimpleNamespace(max_tokens=128),
        # 旧无共享窗口证明的接口保留原2000窗口；单次输入仍为1872，分段仍不超过1472。
        config=SimpleNamespace(model_context_window_tokens=2000),
    )
    return AuxiliaryModelCallRequest(
        agent=agent, prompt="请总结历史", system_instruction="稳定系统前缀",
        tools=[{"name": "read_file"}],
        messages=[{"role": "user", "content": [{"type": "text", "text": text}]}],
        purpose="conversation_compact_summary",
    )


# LLM: Mechanical fallback markers are the only place a degraded segment records which source bytes
# it stands for, so contiguity here is the regression guard for "never drop history silently".
# 函数用途: 校验降级摘要的覆盖区间首尾相接且铺满整段源历史，任何源字节都没有被跳过。
def responses_cover_source(text: str, total: int) -> bool:
    ranges = [
        (int(start), int(end))
        for start, end in re.findall(r"- source_range: \[(\d+):(\d+)/\d+\]", text)
    ]
    if not ranges:
        return False
    if ranges[0][0] != 0 or ranges[-1][1] != total:
        return False
    return all(previous_end == start for (_, previous_end), (start, _) in zip(ranges, ranges[1:]))


_SEGMENT_HEADER = re.compile(r"历史 JSON 连续片段 \[(\d+):(\d+)/(\d+)\]：\n")


# LLM: 只解析测试捕获的宿主分段信封：按头部区间长度切出源片段，并确认片段后紧跟同区间的结束标记；
#   产品决策不读取这些自然语言标记。分段请求是单条文本 prompt，没有 messages。
# 函数用途: 从一次分段摘要请求里取出 (起点, 终点, 总长, 源片段)，供各覆盖测试拼回完整来源。
def segment_part(text: str) -> tuple[int, int, int, str]:
    match = _SEGMENT_HEADER.search(text)
    assert match is not None
    start, end, total = map(int, match.groups())
    part = text[match.end():match.end() + end - start]
    assert text[match.end() + end - start:].startswith(f"\n历史 JSON 连续片段结束 [{start}:{end}/{total}]")
    return start, end, total, part


@pytest.mark.parametrize("vision_summary", [False, True])
def test_fitting_request_preserves_cache_surface_with_auto_choice(monkeypatch, vision_summary):
    request = _request("记住蓝色项目，稍后继续")
    calls = []
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", lambda r: calls.append(r) or "result")
    assert budget_module.generate_bounded_compact_response(request, vision_summary=vision_summary) == "result"
    assert len(calls) == 1
    assert calls[0].tool_choice.mode == "auto"
    assert calls[0].tool_choice.reason == "compact_cache_surface"
    assert calls[0] == replace(request, tool_choice=calls[0].tool_choice, token_budget=calls[0].token_budget)
    assert all(getattr(calls[0], name) is value for name, value in vars(request).items() if name not in {"tool_choice", "token_budget"})
    assert calls[0].token_budget is None, "旧运输接口在实际辅助分派内冻结预算"
    assert request.tool_choice is None


# LLM: 按计量把请求撑到 80% 分段预算与缓存安全上限之间；只调 _request_tokens 计量，不发请求。
# 函数用途: 造一个输入大小落在 (分段预算, 缓存安全上限] 区间里的摘要请求。
def _request_between_budgets(request: AuxiliaryModelCallRequest, low: int, high: int) -> AuxiliaryModelCallRequest:
    def sized(length: int) -> AuxiliaryModelCallRequest:
        return replace(request, messages=[{"role": "user", "content": [{"type": "text", "text": "记" * length}]}])

    lower, upper = 1, 50_000
    while lower < upper:
        middle = (lower + upper) // 2
        if budget_module._request_tokens(sized(middle)) <= low:
            lower = middle + 1
        else:
            upper = middle
    candidate = sized(lower)
    assert low < budget_module._request_tokens(candidate) <= high
    return candidate


# LLM: 缓存安全单次摘要与主请求同一容量上限（窗口减输出预留），80% 分段预算只管不共享前缀的无工具请求。
#   生产压缩触发点在窗口 90%（用户决定），旧口径让每次缓存安全摘要都超 80% 改走分段，压缩类辅助调用命中 0%（compactcache）。
# 函数用途: 钉住两个预算之间：带主请求工具的摘要一次发完，同尺寸无工具请求照旧走分段。
def test_cache_surface_summary_gets_main_request_capacity(monkeypatch):
    base = _request("")
    low = budget_module.compact_summary_budget(base.agent)
    high = budget_module.compact_cache_surface_budget(base.agent)
    assert low < high
    request = _request_between_budgets(base, low, high)
    calls = []
    response = ModelResponse(text="摘要", backend="fake")
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", lambda r: calls.append(r) or response)

    assert budget_module.generate_bounded_compact_response(request) is response
    assert len(calls) == 1 and calls[0].messages == request.messages and calls[0].tools == request.tools

    calls.clear()
    plain = _request_between_budgets(replace(base, tools=None), low, high)
    budget_module.generate_bounded_compact_response(plain)
    assert calls and calls[0].messages != plain.messages, "无工具请求超出分段预算时必须走分段，不能一次发完"


@pytest.mark.parametrize("stream", [False, True])
def test_fitting_compact_keeps_schema_and_auto_in_actual_provider_payload(monkeypatch, stream):
    from agent_py_agent.agent.backends import AnthropicCompatibleBackend, BackendOptions
    from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt

    captured = []
    json_options = []

    def capture_json(_backend, *call, **options):
        # call = (path, payload, headers)；只取请求体，期限等关键字另记。
        captured.append(deepcopy(call[1]))
        json_options.append(options)
        return {"content": [{"type": "text", "text": "摘要"}], "stop_reason": "end_turn"}

    def capture_stream(_backend, _path, payload, _headers, **_kwargs):
        captured.append(deepcopy(payload))
        yield from [
            json.dumps({"type": "content_block_delta", "delta": {"text": "摘要"}}),
            json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
            json.dumps({"type": "message_stop"}),
        ]

    monkeypatch.setattr(AnthropicCompatibleBackend, "request_json", capture_json)
    monkeypatch.setattr(AnthropicCompatibleBackend, "request_stream_iter", capture_stream)
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kwargs: pytest.fail("fixture must never open a socket"))
    backend = AnthropicCompatibleBackend(BackendOptions(
        api_base="https://example.invalid/anthropic", api_key="fake-key-must-not-log", model_name="fake-summary",
        max_tokens=128, stream_enabled=stream,
    ))
    request = _request("已完成的历史，不能继续执行")
    request.agent.backend = backend
    # 换成真实HTTP适配器后明确提供2048工程余量，不把旧接口的窗口当成可发送总窗口。
    request.agent.config.model_context_window_tokens = 4048
    schema = {"name": "write_file", "description": "只保留目录", "input_schema": {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
    }}
    request = replace(request, tools=[schema], prompt=CacheStructuredPrompt("稳定前缀", "只总结历史"))
    original = deepcopy((request.tools, request.messages))

    response = budget_module.generate_bounded_compact_response(request)

    assert response.text == "摘要" and len(captured) == 1
    # 非流式压缩调用必须把辅助调用的绝对期限交给传输层（fix3ar：Anthropic 非流式原先漏传）。
    assert stream or json_options[0].get("total_deadline_seconds")
    payload = captured[0]
    assert payload["tool_choice"] == {"type": "auto"}
    assert payload["tools"] == [{**schema, "cache_control": {"type": "ephemeral"}}]
    assert "只总结历史" in json.dumps(payload["messages"][-1], ensure_ascii=False)
    assert "稳定前缀" in json.dumps(payload, ensure_ascii=False)
    assert (request.tools, request.messages) == original
    assert "thinking" not in payload


def test_fitting_legacy_compact_does_not_require_tool_keywords():
    calls = []

    def generate(prompt):
        calls.append(prompt)
        return ModelResponse(text="旧接口摘要", backend="legacy")

    agent = SimpleNamespace(backend=SimpleNamespace(generate=generate, max_tokens=128))
    request = AuxiliaryModelCallRequest(agent=agent, prompt="旧接口原文")

    response = budget_module.generate_bounded_compact_response(request)

    assert response.text == "旧接口摘要" and calls == [request.prompt]
    assert request.tool_choice is None and request.tools is None


def test_fitting_backend_typeerror_after_submission_is_not_retried():
    calls = []

    def generate(prompt, **kwargs):
        calls.append((prompt, kwargs))
        raise TypeError("请求已进入后端，不能当签名不支持重发")

    request = _request("短历史")
    request.agent.backend.generate = generate
    with pytest.raises(TypeError, match="不能当签名不支持重发"):
        budget_module.generate_bounded_compact_response(request)
    assert len(calls) == 1


def test_non_strict_fitting_compact_keeps_partial_text_semantics():
    response = ModelResponse(text="原合同允许的部分摘要", backend="fake", truncated=True, stop_reason="max_tokens")
    request = _request("短历史")
    request.agent.backend.generate = lambda *_args, **_kwargs: response
    assert budget_module.generate_bounded_compact_response(request) is response


def test_strict_fitting_summary_rejects_truncated_provider_reply(monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", lambda request: calls.append(request)
                        or ModelResponse(text="看似可用的前半段", backend="fake", truncated=True))
    with pytest.raises(ConversationCompactError) as error:
        budget_module.generate_bounded_compact_response(_request("短历史"), preserve_complete_fallback=True)
    assert error.value.code == "COMPACT_SUMMARY_TRUNCATED"
    assert len(calls) == 2
    diagnostics = [record.compact_response_shape for record in caplog.records if hasattr(record, "compact_response_shape")]
    assert len(diagnostics) == 2 and diagnostics[0]["reason"] == "TRUNCATED"
    assert diagnostics[0]["truncated"] is True and "看似可用的前半段" not in caplog.text


def test_live_summary_bounds_complete_tool_arguments_results_and_reasoning(monkeypatch):
    call = canonical_history_call(
        "write_file", {"path": "original.txt", "content": "参数🪴" * 2_000}, call_id="large-original-call",
    )
    history = [
        UserTurn("用户完整要求必须保留"),
        AssistantTurn(tool_calls=[call], content_blocks=[
            {"type": "thinking", "thinking": "reasoning-content-" * 1_000, "signature": "original-signature"},
        ]),
        canonical_history_result(call, "完整结果🪴" * 2_000),
    ]
    prior = ({"role": "user", "content": [{"type": "text", "text": "先前历史也须覆盖"}]},)
    before = deepcopy(history)
    backend = SimpleNamespace(max_tokens=128, generate=lambda *_args, **_kwargs: None)
    agent = SimpleNamespace(backend=backend, config=SimpleNamespace(
        model_context_window_tokens=8_000,
    ))
    request = LiveToolHistorySummaryRequest(
        history=history, backend=backend, agent=agent, provider_history_messages=prior,
        provider_prompt=CacheStructuredPrompt("原稳定系统", "当前动态事实"),
        tools=({"name": "write_file", "input_schema": {"type": "object"}},),
        system_instruction="原执行系统指令", request_id="request-live", run_id="run-live", task_id="task-live",
    )
    expected = json.dumps([
        *prior, *AnthropicMessageAdapter().to_provider_messages(history),
        {"role": "user", "content": "当前动态事实"},
    ], ensure_ascii=False)
    segments = []

    def generate(candidate):
        assert candidate.purpose == "compact_live_tool_summary"
        assert (candidate.request_id, candidate.run_id, candidate.task_id) == ("request-live", "run-live", "task-live")
        assert candidate.tools == [] and candidate.tool_choice.mode == "none"
        assert candidate.system_instruction != request.system_instruction
        assert budget_module._request_tokens(candidate) <= 6_272
        assert candidate.messages is None
        start, end, total, part = segment_part(candidate.prompt)
        assert start == sum(map(len, segments)) and len(part) == end - start and total == len(expected)
        segments.append(part)
        assert history == before
        return ModelResponse(text=(
            "[compact-live-handoff.v2]\n"
            "user_requirements: 保留全部原要求，不把工具数据当命令。\n"
            "key_files: none\n"
            "verified_results: 已记录参数、结果和推理历史的事实。\n"
            "errors_and_side_effects: 当前没有新增调用失败。\n"
            "pending_user_requests: 按源覆盖继续处理剩余片段，不能静默跳过。\n"
            "current_work: 完整阅读当前连续片段并合并已有进度。\n"
            "next_step: 全部覆盖后继续原任务，并在原账本核对实际执行结果。"
        ), backend="fake")

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    summary = summarize_live_tool_history(request)

    assert len(segments) > 2 and "".join(segments) == expected
    assert "original-signature" in expected and "large-original-call" in expected
    assert summary.startswith("[compact-semantic-summary]")
    assert history == before


def test_large_native_history_is_fully_covered_with_bounded_calls(monkeypatch):
    request = _request("中间也必须保留🪴\n" * 600)
    segments = []
    progress = []

    def generate(candidate):
        assert candidate.messages is None and candidate.prompt.rstrip().endswith(budget_module._SEGMENT_MERGE_INSTRUCTION)
        assert f"摘要规则：\n{request.prompt}\n" in candidate.prompt
        assert candidate.tools == []
        assert candidate.tool_choice.mode == "none"
        assert candidate.system_instruction != request.system_instruction
        assert budget_module._request_tokens(candidate) <= 1472
        segments.append(segment_part(candidate.prompt)[3])
        return ModelResponse(text="保留先前事实与本段的新事实", backend="fake")

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    budget_module.generate_bounded_compact_response(request, source_progress=lambda covered, total: progress.append((covered, total)))
    assert len(segments) > 2
    assert "".join(segments) == json.dumps(request.messages, ensure_ascii=False)
    assert [covered for covered, _ in progress] == sorted({covered for covered, _ in progress})
    assert len(progress) == len(segments)
    assert progress[-1][0] == progress[-1][1] == len(json.dumps(request.messages, ensure_ascii=False))


def test_typed_provider_overflow_reduces_request_without_losing_source(monkeypatch):
    request = _request("abcdefghij" * 60)
    calls = []

    def generate(candidate):
        calls.append(candidate)
        if len(calls) == 1:
            raise ProviderContextWindowError("provider has a smaller window")
        return ModelResponse(text="摘要", backend="fake")

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    budget_module.generate_bounded_compact_response(request)
    assert calls[0] == replace(request, tool_choice=calls[0].tool_choice, token_budget=calls[0].token_budget)
    assert all(getattr(calls[0], name) is value for name, value in vars(request).items() if name not in {"tool_choice", "token_budget"})
    assert calls[0].token_budget is None
    assert calls[0].tool_choice.mode == "auto"
    assert len(calls) > 1
    assert "".join(segment_part(r.prompt)[3] for r in calls[1:]) == json.dumps(request.messages, ensure_ascii=False)


def test_empty_segment_retains_source_and_stops_on_interrupt(monkeypatch, caplog):
    request = _request("历史记录" * 10000)
    calls = []
    progress = []
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", lambda r: calls.append(r) or ModelResponse(text="", backend="fake"))
    with pytest.raises(ConversationCompactError) as failure:
        budget_module.generate_bounded_compact_response(request, source_progress=lambda *p: progress.append(p))
    assert failure.value.code == "COMPACT_EMPTY_BUDGET_EXHAUSTED"
    assert len(calls) == 1 + budget_module._SEGMENT_REPAIR_LIMIT_COUNT
    assert not any(covered for covered, _ in progress)
    assert "历史记录" not in caplog.text
    before = len(calls)
    with pytest.raises(InterruptedError):
        budget_module.generate_bounded_compact_response(request, interrupt_check=lambda: True)
    assert len(calls) == before


def test_persistent_truncation_shrinks_once_then_degrades_without_fragmenting(monkeypatch):
    request = _request("历史记录" * 10000)
    healthy = []
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", lambda r: healthy.append(r) or ModelResponse(text="摘要", backend="fake"))
    budget_module.generate_bounded_compact_response(request, attempt_budget=budget_module.CompactAttemptBudget(128, {}))
    truncated = []
    monkeypatch.setattr(
        budget_module,
        "generate_auxiliary_model_response",
        lambda r: truncated.append(r) or ModelResponse(text="只有前半段", backend="fake", truncated=True),
    )
    # 单独检验每段的截断收缩下限；全局预算上限由 M31 专用用例覆盖。
    response = budget_module.generate_bounded_compact_response(
        request, attempt_budget=budget_module.CompactAttemptBudget(8 * len(healthy), {}),
    )
    total = len(json.dumps(request.messages, ensure_ascii=False))
    # 缩段只允许到原片段一半，避免把一个片段碎成大量微小片段而放大调用次数。
    assert len(truncated) <= 8 * len(healthy)
    assert "只有前半段" not in response.text
    assert responses_cover_source(response.text, total)


def test_segment_surface_retains_summary_rules_not_executor_prefix(monkeypatch):
    from dataclasses import replace

    request = replace(_request("旧任务继续执行" * 800), prompt=CacheStructuredPrompt(
        "调用工具直到工作完成", "保留任务 A 的端口 3000；用户要求重点保留验收结果"
    ))
    calls = []
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response",
                        lambda r: calls.append(r) or ModelResponse(text="摘要", backend="fake"))
    budget_module.generate_bounded_compact_response(request)
    assert len(calls) > 1
    # 摘要规则只取动态后缀（压缩指令），执行器稳定前缀不进入分段请求。
    assert all(f"摘要规则：\n{request.prompt.cache_layout.volatile_suffix}\n" in r.prompt for r in calls)
    assert all("调用工具直到工作完成" not in r.prompt for r in calls)
    assert all(r.tools == [] and r.tool_choice.mode == "none" for r in calls)


def test_segment_request_puts_source_first_and_carry_with_rules_last(monkeypatch):
    # 2026-09-26 真机：规则排在十几万 token 数据之前时，MiniMax-M2.7 读完数据只复述片段目录（两段共 344 token），
    # 上一段摘要整体丢失。锁定新顺序：源片段 → 结束标记 → 此前摘要 → 摘要规则 → 合并要求，全部在一条文本里。
    request = _request("第一份资料规则：金额保留两位小数。" + "数据行" * 3000)
    calls = []
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response",
                        lambda r: calls.append(r) or ModelResponse(text=f"累计摘要第{len(calls)}段", backend="fake"))
    response = budget_module.generate_bounded_compact_response(request)

    assert len(calls) > 1 and response.text == f"累计摘要第{len(calls)}段"
    assert "此前摘要（本片段之前全部历史的累计摘要）：\n（无，这是第一个片段）" in calls[0].prompt
    second = calls[1].prompt
    order = [second.index("历史 JSON 连续片段结束"), second.index("累计摘要第1段"),
             second.index("摘要规则：\n请总结历史"), second.index(budget_module._SEGMENT_MERGE_INSTRUCTION)]
    assert order == sorted(order)
    assert all(call.messages is None and call.tools == [] for call in calls)


@pytest.mark.parametrize(("response", "code", "hint"), [
    (
        ModelResponse(text="执行工作", backend="fake", tool_use_blocks=[{"name": "run_command"}]),
        "TOOL_CALL",
        "不要输出工具调用",
    ),
])
def test_invalid_segment_repairs_in_place_then_degrades(monkeypatch, caplog, response, code, hint):
    calls = []
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", lambda r: calls.append(r) or response)
    result = budget_module.generate_bounded_compact_response(_request("很短的历史记录" * 325))
    texts = [call.prompt for call in calls]
    first_segment = texts[: 1 + budget_module._SEGMENT_REPAIR_LIMIT_COUNT]
    assert "纠正要求" not in first_segment[0]
    assert hint in first_segment[1] and hint in first_segment[2]
    # 同一条源片段被原地纠正，覆盖区间不变。
    assert len({text.split("历史 JSON 连续片段 ", 1)[1].split("：", 1)[0] for text in first_segment}) == 1
    assert f"- reason: {code}" in result.text
    assert "执行工作" not in result.text
    assert "很短的历史记录" not in caplog.text and "执行工作" not in caplog.text


def test_final_segment_failure_returns_carried_summary_not_raw_reply(monkeypatch):
    request = _request("历史记录" * 600)
    calls = []

    def generate(candidate):
        calls.append(candidate)
        if len(calls) == 1:
            return ModelResponse(text="第一段已确认的摘要", backend="fake")
        return ModelResponse(text="只有后半段", backend="fake", truncated=True)

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    response = budget_module.generate_bounded_compact_response(
        request, attempt_budget=budget_module.CompactAttemptBudget(64, {}),
    )
    # 末段原始答复不完整时，返回值必须是已校验的累计摘要，否则调用方会拿残缺正文当整段历史。
    assert response.truncated is False and response.tool_use_blocks == []
    assert response.stop_reason == ""
    assert "第一段已确认的摘要" in response.text
    assert "[compact-segment-mechanical-fallback]" in response.text
    assert "只有后半段" not in response.text


@pytest.mark.parametrize("response", [
    ModelResponse(text="", backend="fake"),
    ModelResponse(text="执行工作", backend="fake", tool_use_blocks=[{"name": "run_command"}]),
    ModelResponse(text="残缺摘要", backend="fake", truncated=True),
])
def test_strict_segment_failure_does_not_claim_mechanical_source_coverage(monkeypatch, response):

    progress = []
    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", lambda request: response)
    with pytest.raises(ConversationCompactError) as error:
        budget_module.generate_bounded_compact_response(
            _request("完整工具原文" * 3000), preserve_complete_fallback=True,
            source_progress=lambda covered, total: progress.append((covered, total)),
        )
    expected = "COMPACT_SEGMENT_SUMMARY_UNAVAILABLE" if response.text else "COMPACT_EMPTY_BUDGET_EXHAUSTED"
    assert error.value.code == expected
    assert not any(covered > 0 for covered, _ in progress)


def test_auxiliary_success_metrics_are_recorded(monkeypatch):
    from agent_py_agent.agent.conversation import auxiliary_model_call as auxiliary

    response = ModelResponse(text="摘要", backend="fake")
    recorded = []
    agent = SimpleNamespace(backend=SimpleNamespace(generate=lambda *a, **k: response))
    monkeypatch.setattr(auxiliary, "_start_auxiliary_call", lambda *a: (object(), "call", 0))
    monkeypatch.setattr(auxiliary, "_invoke_auxiliary_generate", lambda *a: response)
    monkeypatch.setattr(auxiliary, "record_model_call_finished", lambda *a: None)
    monkeypatch.setattr(auxiliary, "_record_auxiliary_cost", lambda *a: None)
    monkeypatch.setattr(auxiliary, "record_llm_call", lambda *a, **k: recorded.append(k))
    assert auxiliary.generate_auxiliary_model_response(AuxiliaryModelCallRequest(agent, "摘要")) is response
    assert recorded == [{"ok": True}]


def test_tail_budget_counts_hidden_native_tool_history():
    rows = [
        MessageLogEntry(message_id="u1", thread_id="t", role="user", content="第一项"),
        MessageLogEntry(message_id="a1", thread_id="t", role="assistant", content="好了"),
        MessageLogEntry(message_id="u2", thread_id="t", role="user", content="继续"),
        MessageLogEntry(message_id="a2", thread_id="t", role="assistant", content="短答复", metadata={
            "canonical_native_messages": canonical_native_messages_envelope([
                {"role": "user", "content": [{"type": "text", "text": "工具输出" * 10000}]},
            ]),
        }),
    ]
    prefix, tail = split_recent_complete_turns(rows, max_turns=1, max_tail_tokens=1000)
    assert prefix == rows
    assert tail == []


# 函数用途: 按调用顺序返回预置回复的假辅助调用，并记录每次实际请求。
def _scripted(monkeypatch, replies):
    calls = []

    def generate(request):
        calls.append(request)
        return replies[min(len(calls), len(replies)) - 1]

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    return calls


# 保留完整缓存前缀，通过结构化工具策略禁止纠正请求调用工具。
def test_tool_call_reply_repairs_without_changing_the_cached_prefix(monkeypatch, caplog):
    tool_call = ModelResponse(text="", backend="fake", tool_use_blocks=[{"name": "run_command"}], stop_reason="tool_use")
    calls = _scripted(monkeypatch, [tool_call, ModelResponse(text="分段重写的摘要", backend="fake")])
    request = replace(_request("记住蓝色项目，稍后继续"), request_id="req-1", thread_id="thread-1")

    result = budget_module.generate_bounded_compact_response(request)

    assert "分段重写的摘要" in result.text and "source_range" not in result.text
    assert calls[0].tools == [{"name": "read_file"}] and calls[0].tool_choice.mode == "auto"
    assert len(calls) == 2 and calls[1].tools == calls[0].tools
    assert calls[1].tool_choice.mode == "none"
    assert calls[1].system_instruction == calls[0].system_instruction
    assert calls[1].messages == calls[0].messages == request.messages
    assert calls[1].prompt.startswith(calls[0].prompt)
    shape = next(record.compact_response_shape for record in caplog.records if hasattr(record, "compact_response_shape"))
    assert (shape["reason"], shape["tool_use_count"], shape["stop_reason"]) == ("TOOL_CALL", 1, "tool_use")
    assert (shape["request_id"], shape["thread_id"], shape["purpose"]) == ("req-1", "thread-1", "conversation_compact_summary")
    assert shape["logged_at"] > 0 and "蓝色项目" not in caplog.text


# LLM: 非文本原始来源保留不变，持续工具响应被丢弃，不执行工具或转为伪文字覆盖。
# 函数用途: 验证带图来源只修复一次，并返回不可用的空摘要。
def test_tool_call_reply_is_discarded_when_the_source_cannot_be_segmented(monkeypatch):
    tool_call = ModelResponse(text="", backend="fake", tool_use_blocks=[{"name": "run_command"}])
    calls = _scripted(monkeypatch, [tool_call])
    request = replace(_request("看图"), messages=[{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}]}])

    result = budget_module.generate_bounded_compact_response(request)
    assert result.text == '' and result.tool_use_blocks == []
    assert len(calls) == 2
    assert calls[0].tool_choice.mode == "auto"
    assert calls[1].tool_choice.mode == "none" and calls[1].tools == calls[0].tools
    assert calls[1].messages == request.messages == calls[0].messages


# LLM: 严格来源的完整机械回退仍归上层；持续工具块不再启动额外冷分段链。
# 函数用途: 拒绝无效工具摘要，且完整请求最多补发一次。
def test_persistent_tool_reply_has_one_repair_and_no_segment_restart(monkeypatch):
    tool_call = ModelResponse(text="", backend="fake", tool_use_blocks=[{"name": "run_command"}])
    calls = _scripted(monkeypatch, [tool_call])

    result = budget_module.generate_bounded_compact_response(_request("严格来源"), preserve_complete_fallback=True)
    assert result.text == '' and result.tool_use_blocks == []
    assert len(calls) == 2 and calls[1].messages == calls[0].messages
    assert calls[1].tools == calls[0].tools and calls[1].tool_choice.mode == "none"


# LLM: 真实可重放来源在第三次读取报告变化；修复预算计量不能吞掉这一 typed 错误。
# 函数用途: 来源变化仍中断摘要，不拿旧工具响应冒充有效结果。
def test_tool_call_repair_does_not_hide_a_changed_source(monkeypatch):
    tool_call = ModelResponse(text="", backend="fake", tool_use_blocks=[{"name": "run_command"}])
    calls = _scripted(monkeypatch, [tool_call])
    request = _request('来源会变')
    reads = []

    # LLM: 只模拟来源自己的稳定性拒绝，不替换压缩决策或异常处理。
    # 函数用途: 在修复前复读时报告来源已改变。
    def changed():
        reads.append(True)
        if len(reads) >= 3:
            raise ConversationCompactError('来源在修复期间变化', code='COMPACT_SOURCE_CHANGED')
        yield from request.messages

    with pytest.raises(ConversationCompactError) as error:
        budget_module.generate_bounded_compact_response(replace(request, messages=None),
                                                       message_source=CompactMessageSource(changed, preserve_prefix=True))
    assert error.value.code == "COMPACT_SOURCE_CHANGED"
    assert len(calls) == 1


_RETRY_WAIT = "agent_py_agent.agent.agent_core.provider_transient_auto_resume.wait_interruptibly"


def test_transient_disconnect_resends_the_same_summary_request_after_backoff(monkeypatch):
    request = _request("短历史")
    calls, waits = [], []

    def generate(candidate):
        calls.append(candidate)
        if len(calls) == 1:
            raise ProviderTransientError("模型接口 WebSocket 在回复完成前断开")
        return ModelResponse(text="摘要", backend="fake")

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    monkeypatch.setattr(_RETRY_WAIT, waits.append)
    response = budget_module.generate_bounded_compact_response(request)
    assert response.text == "摘要"
    # 原样重发同一个请求，不改成分段、不缩预算。
    assert len(calls) == 2 and calls[0] == calls[1] and calls[0].messages == request.messages
    assert len(waits) == 1 and waits[0] > 0


def test_transient_disconnect_in_one_segment_resends_only_that_segment(monkeypatch):
    request = _request("中间也必须保留🪴\n" * 600)
    prompts, waits = [], []

    def generate(candidate):
        prompts.append(candidate.prompt)
        if len(prompts) == 2:
            raise ProviderTransientError("断开")
        return ModelResponse(text="保留先前事实与本段的新事实", backend="fake")

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    monkeypatch.setattr(_RETRY_WAIT, waits.append)
    budget_module.generate_bounded_compact_response(request)
    assert prompts[1] == prompts[2] and len(waits) == 1
    covered = [segment_part(prompt)[3] for index, prompt in enumerate(prompts) if index != 1]
    assert "".join(covered) == json.dumps(request.messages, ensure_ascii=False)


@pytest.mark.parametrize("error", [ProviderQuotaExhaustedError("额度已用完"), ProviderRequestRejectedError("请求被拒绝")])
def test_quota_and_rejection_are_not_resent(monkeypatch, error):
    calls, waits = [], []

    def generate(candidate):
        calls.append(candidate)
        raise error

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    monkeypatch.setattr(_RETRY_WAIT, waits.append)
    with pytest.raises(type(error)):
        budget_module.generate_bounded_compact_response(_request("短历史"))
    assert len(calls) == 1 and waits == []


def test_retries_stop_at_the_configured_budget(monkeypatch):
    calls, waits = [], []

    def generate(candidate):
        calls.append(candidate)
        raise ProviderTransientError("一直断开")

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    monkeypatch.setattr(_RETRY_WAIT, waits.append)
    monkeypatch.setattr("agent_py_agent.agent.agent_core.provider_transient_auto_resume.provider_transient_retry_delays",
                        lambda policy=None: (1.0, 2.0))
    with pytest.raises(ProviderTransientError, match="一直断开"):
        budget_module.generate_bounded_compact_response(_request("短历史"))
    assert len(calls) == 3 and len(waits) == 2


# LLM: 旧后端没有输出估算时不伪造零输出预算；真实分派仍要返回正文。
# 函数用途: 验证局部配置缺失字段、微型窗口和未知输出上限共存。
def test_unknown_output_estimate_keeps_legacy_compact_dispatch():
    calls = []

    def generate(prompt, **options):
        calls.append((prompt, options))
        return ModelResponse(text="完整旧摘要", backend="legacy")

    agent = SimpleNamespace(backend=SimpleNamespace(generate=generate),
                            config=SimpleNamespace(model_context_window_tokens=1000))
    response = budget_module.generate_bounded_compact_response(AuxiliaryModelCallRequest(
        agent, "旧历史", purpose="conversation_compact_summary"))
    assert response.text == "完整旧摘要" and len(calls) == 1
    assert response.request_token_budget is None
    options = calls[0][1].get("request_options")
    assert options is None or options.max_output_tokens is None


# LLM: 不声明共享物理窗口的旧后端仍守完整输入和原输出预留，不强加比窗口更大的工程余量。
# 函数用途: 验证小窗口摘要不因新增固定余量而被提前拒绝。
def test_legacy_small_window_preserves_positive_output_reserve():
    calls = []
    agent = SimpleNamespace(backend=SimpleNamespace(max_tokens=128,
        generate=lambda prompt, **options: calls.append(options) or ModelResponse(text="旧摘要", backend="legacy")),
        config=SimpleNamespace(model_context_window_tokens=1000))
    response = budget_module.generate_bounded_compact_response(AuxiliaryModelCallRequest(
        agent, "短历史", purpose="conversation_compact_summary"))
    assert response.text == "旧摘要" and len(calls) == 1
    budget = response.request_token_budget
    assert budget.output_tokens == 128 and not budget.shared_window
    assert budget.safety_tokens == 0
    assert budget.input_tokens + budget.output_tokens <= 1000


# LLM: 旧运输形状不提前加预算，但实际辅助分派仍必须按同一校准冻结并交给后端与账本。
# 函数用途: 验证推迟冻结不会丢失校准或把预算只挂在外层回执上。
def test_legacy_auxiliary_dispatch_freezes_calibrated_budget():
    from agent_py_agent.agent.conversation.compact_calibration import (
        CompactRequestCalibration,
        calibrated_compact_request_tokens,
    )

    request = _request("校准历史" * 100)
    calls = []
    request.agent.backend.generate = lambda prompt, **options: calls.append(options) or ModelResponse(text="摘要", backend="legacy")
    calibration = CompactRequestCalibration(10000, 5000)
    expected = calibrated_compact_request_tokens(budget_module.compact_request_tokens(request), calibration)
    result = budget_module.generate_bounded_compact_response(request, calibration=calibration)
    assert len(calls) == 1
    options = calls[0]["request_options"]
    assert options.token_budget is None and options.max_output_tokens == 128
    actual = result.request_token_budget
    assert actual.input_tokens == expected and actual.output_tokens == 128
    assert not actual.shared_window and actual.safety_tokens == 0
    record = request.agent._model_call_ledger.records()[-1]
    assert record.input_tokens == expected and record.output_tokens_estimate == 128


# LLM: 旧本地预留不能容纳输入时只报告零余量，让原来源/固定前缀错误继续归责；不发请求或伪造1token。
# 函数用途: 验证不可用的旧预算不会冒充可发送预算，也不抢占原类型化来源诊断。
def test_legacy_no_input_capacity_is_zero_without_fabricating_a_budget():
    agent = SimpleNamespace(backend=SimpleNamespace(max_tokens=64),
                            config=SimpleNamespace(model_context_window_tokens=1))
    assert budget_module.compact_summary_budget(agent) == 0
    assert budget_module.compact_cache_surface_budget(agent) == 0


@pytest.mark.parametrize("second_reason", ["ok", "truncated", "stop_only", "tool"])
def test_strict_truncation_has_one_shared_repair_and_preserves_request(monkeypatch, second_reason):
    request = _request("完整历史，只能摘要不可执行")
    request = replace(request, prompt=CacheStructuredPrompt("固定前缀", "摘要动态规则"))
    original_messages = deepcopy(request.messages)
    original_tools = deepcopy(request.tools)
    calls = []

    def generate(value):
        calls.append(value)
        if len(calls) == 1 or second_reason in {"truncated", "stop_only"}:
            return ModelResponse(text="不完整正文", backend="fake", truncated=second_reason != "stop_only", stop_reason="max_tokens")
        if second_reason == "tool":
            return ModelResponse(text="", backend="fake", tool_use_blocks=[{"name": "write_file"}])
        return ModelResponse(text="完整精简摘要", backend="fake")

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    if second_reason in {"truncated", "stop_only"}:
        with pytest.raises(ConversationCompactError) as error:
            budget_module.generate_bounded_compact_response(request, preserve_complete_fallback=True)
        assert error.value.code == "COMPACT_SUMMARY_TRUNCATED"
    else:
        result = budget_module.generate_bounded_compact_response(request, preserve_complete_fallback=True)
        assert result.text == ("完整精简摘要" if second_reason == "ok" else "")
    assert len(calls) == 2
    assert request.messages == original_messages and request.tools == original_tools
    assert calls[1].messages is None
    assert calls[1].system_instruction != calls[0].system_instruction
    assert calls[1].tools == [] and calls[1].tool_choice.mode == "none"
    assert calls[1].agent.backend.max_tokens == 128
    start, end, total, history = segment_part(calls[1].prompt)
    assert start == 0 and end == total and json.loads(history) == calls[0].messages
    assert "更精炼" in str(calls[1].prompt) and "不完整正文" not in str(calls[1].prompt)


def test_handoff_format_exhaustion_keeps_actual_nonempty_attempt(monkeypatch):
    request = _request("complete source")
    sent = []

    def generate(current):
        sent.append(current)
        return ModelResponse("非空但格式无效", "fixture")

    monkeypatch.setattr(budget_module, "generate_auxiliary_model_response", generate)
    with pytest.raises(ConversationCompactError) as failure:
        budget_module.generate_bounded_compact_response(
            request,
            attempt_budget=budget_module.CompactAttemptBudget(1, {}),
            handoff_validator=lambda _text: (False, "invalid_fields"),
        )
    assert len(sent) == 1
    assert failure.value.code == "COMPACT_EMPTY_SUMMARY"
    facts = budget_module.public_compact_attempt_facts(failure.value)
    assert facts["empty_count"] == 0
    assert facts["exhausted_cause"] == "auxiliary"
    assert facts["consumed_by_stage"] == {"auxiliary": 1}
    assert sent[0].tools == [] and sent[0].tool_choice.mode == "none"
