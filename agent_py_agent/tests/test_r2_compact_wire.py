import base64
import json
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import (
    AnthropicCompatibleBackend,
    BackendOptions,
    OpenAICompatibleBackend,
)
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.responses import OpenAIResponsesBackend
from agent_py_agent.agent.backends.tool_ir import AssistantTurn
from agent_py_agent.agent.conversation.active_turn_compact import (
    ActiveTurnArchiveCompactRequest,
    CarriedToolCompactSource,
    compact_carried_active_turn_archive,
)
from agent_py_agent.agent.conversation.auxiliary_model_call import AuxiliaryModelCallRequest
from agent_py_agent.agent.conversation.compact_calibration import CompactRequestCalibration
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_message_source import (
    CompactMessageSource,
    summary_source_message,
)
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_request_budget import (
    CompactAttemptBudget,
    compact_request_tokens,
    generate_bounded_compact_response,
)
from agent_py_agent.agent.conversation.compact_summary_view import (
    THREAD_COMPACT_SCOPE,
    AppliedCompactContext,
    resolve_compact_summary_view,
)
from agent_py_agent.agent.conversation.compact_tool_identity import compact_tool_refs
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_archive import estimate_tokens
from agent_py_agent.agent.prompting_parts.cache_layout import CacheStructuredPrompt
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_history_call,
    canonical_history_result,
)
from agent_py_agent.tests.test_compact_request_budget import _request, segment_part
from agent_py_agent.tests.test_native_tool_ir_compact_and_orphan_sweep import (
    CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR,
    _carried_record,
    _native_agent,
    _valid_live_handoff,
)


def _reply(protocol, *, complete, complete_text):
    text = complete_text if complete else "未完摘要"
    if protocol == "anthropic":
        return {"content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn" if complete else "max_tokens"}
    if protocol == "chat":
        return {"choices": [{"message": {"role": "assistant", "content": text},
                             "finish_reason": "stop" if complete else "length"}]}
    return {
        "status": "completed" if complete else "incomplete",
        "incomplete_details": None if complete else {"reason": "max_output_tokens"},
        "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": text}]}],
    }


@contextmanager
def _provider(protocol, *, complete_text="完整摘要", replies=()):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, payload))
            index = len(requests) - 1
            response = (replies[index] if index < len(replies) else
                        _reply(protocol, complete=not payload.get("tools"), complete_text=complete_text))
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        runner = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            runner.join()


def _transcript():
    messages = [
        {"role": "user", "content": "先核对示例表。"},
        {"role": "assistant", "content": [
            {"type": "responses_reasoning", "model": "fixture-summary", "item": {
                "type": "reasoning", "id": "reasoning_fixture", "encrypted_content": "fixture-ciphertext",
                "summary": [{"type": "summary_text", "text": "核对结果可读。"}],
            }},
            {"type": "text", "text": "已核对首项。"},
        ]},
        {"role": "user", "content": "上一代摘要：保留原路径和数字。"},
    ]
    for idx in range(150):
        call_id = f"call_{idx}"
        messages.extend([
            {"role": "assistant", "content": [
                {"type": "text", "text": f"记录 {idx}"},
                {"type": "tool_use", "id": call_id, "name": "read_file", "input": {"x": idx}},
            ]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id,
                                         "content": f"结果 {idx}"}]},
        ])
    return messages


def _single_user_text(payload, protocol):
    assert not payload.get("tools")
    wire = payload["input" if protocol == "responses" else "messages"]
    roles = [message.get("role") for message in wire if message.get("role") != "system"]
    block_types = sorted({block.get("type", "") for item in wire
                         for block in item.get("content", []) if isinstance(block, dict)})
    wire_types = sorted({item["type"] for item in wire if "type" in item})
    assert roles == ["user"], (len(roles), roles[:5], roles[-3:], block_types, wire_types)
    assert all(not item.get("tool_calls") and item.get("type") not in {"function_call", "function_call_output"}
               for item in wire)
    content = wire[-1]["content"]
    if isinstance(content, list):
        assert all(block["type"] in {"text", "input_text"} for block in content)
        content = "".join(block["text"] for block in content)
    return content


@pytest.mark.parametrize(("protocol", "backend_type", "route"), [
    ("anthropic", AnthropicCompatibleBackend, "/messages"),
    ("chat", OpenAICompatibleBackend, "/chat/completions"),
    ("responses", OpenAIResponsesBackend, "/responses"),
])
@pytest.mark.parametrize("mode", ["strict", "shared-strict", "live-handoff"])
def test_compact_final_slot_is_real_ordered_tool_free_wire(protocol, backend_type, route, mode):
    shared_prefix = mode == "shared-strict"
    handoff_validator = (lambda text: (text == "完整摘要", "HANDOFF_FIXTURE")) if mode == "live-handoff" else None
    messages = _transcript()
    tools = [{"name": "read_file", "description": "Read fixture data",
              "input_schema": {"type": "object", "properties": {"x": {"type": "integer"}}}}]
    source = CompactMessageSource(lambda: iter(messages), preserve_prefix=True) if shared_prefix else None
    budget = CompactAttemptBudget(3, {})
    assert budget.consume("transient")
    instruction = "按源记录总结完整历史，保留未完成项。"
    with _provider(protocol) as (url, calls):
        backend = backend_type(BackendOptions(
            api_base=url, api_key="localhost-test-key", model_name="fixture-summary",
            max_tokens=128, stream_enabled=False,
        ))
        request = AuxiliaryModelCallRequest(
            agent=SimpleNamespace(backend=backend, config=SimpleNamespace(model_context_window_tokens=65_536)),
            prompt=CacheStructuredPrompt("缓存面稳定规则", instruction),
            messages=None if shared_prefix else messages,
            tools=tools,
            system_instruction="复用的宿主指令",
            purpose="conversation_compact_summary",
        )
        response = generate_bounded_compact_response(
            request, message_source=source, preserve_complete_fallback=mode != "live-handoff",
            attempt_budget=budget, handoff_validator=handoff_validator,
        )
    assert response.text == "完整摘要"
    assert budget.remaining == 0 and budget.consumed_by_stage == {"transient": 1, "cached": 1, "auxiliary": 1}
    assert len(calls) == 2 and all(path.endswith(route) for path, _ in calls)
    assert calls[0][1]["tools"]
    final = calls[-1][1]
    assert not final.get("tools")
    limit = {"anthropic": "max_tokens", "chat": "max_tokens", "responses": "max_output_tokens"}[protocol]
    assert final[limit] == calls[0][1][limit] == 128
    content = _single_user_text(final, protocol)
    _, end, total, history = segment_part(content)
    assert end == total
    assert json.loads(history) == [summary_source_message(item) for item in messages]
    assert "fixture-ciphertext" not in history and "核对结果可读。" in history
    assert content.rindex(instruction) > content.index("历史 JSON 连续片段结束")
    assert "缓存面稳定规则" not in json.dumps(final, ensure_ascii=False)


def test_shared_final_slot_rejects_replayed_source_change_before_transport():
    request = _request("unused")
    reads = 0

    def source():
        nonlocal reads
        reads += 1
        # 两次连续重读总会观察到等长替换，前置测量次数不影响复现。
        yield {"role": "user", "content": "变更" if reads % 2 == 0 else "原文"}

    with pytest.raises(ConversationCompactError) as failure:
        generate_bounded_compact_response(
            replace(request, messages=None),
            message_source=CompactMessageSource(source, preserve_prefix=True),
            attempt_budget=CompactAttemptBudget(1, {}),
            preserve_complete_fallback=True,
        )
    assert failure.value.code == "COMPACT_SOURCE_CHANGED"


def test_independent_final_slot_never_serializes_unsupported_media():
    request = _request("unused")
    media = {"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": "fixture"}}]}
    budget = CompactAttemptBudget(1, {})
    with pytest.raises(ConversationCompactError) as failure:
        generate_bounded_compact_response(
            replace(request, messages=[media]), attempt_budget=budget, preserve_complete_fallback=True,
        )
    assert failure.value.code == "COMPACT_SOURCE_NON_TEXT"
    assert budget.remaining == 1 and budget.consumed_by_stage == {}


@pytest.mark.parametrize(("protocol", "backend_type"), [
    ("anthropic", AnthropicCompatibleBackend),
    ("chat", OpenAICompatibleBackend),
    ("responses", OpenAIResponsesBackend),
])
def test_active_turn_archive_without_cache_fork_sends_text_only_and_commits(tmp_path, protocol, backend_type):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"channel": "test", "channel_conversation_id": "r2-wire-active"})
    agent = _native_agent(tmp_path)
    agent.config.model_context_window_tokens = 65_536
    agent.conversation_store = store
    agent.home_paths = SimpleNamespace(owner_compact_dir=tmp_path / "compact")
    records = [_carried_record(index) for index in range(1, 6)]
    record = records[-1]
    call = canonical_history_call(
        "read_file", {"path": "artifact-5.txt"},
        call_id=record["call_id"], run_id=record["run_id"],
        attempt_id=record["attempt_id"], turn_id=record["turn_id"],
    )
    ir = (AssistantTurn(text="本轮已发出只读工具。", tool_calls=[call]),
          canonical_history_result(call, "非归档预览：保留真实工具结果原文。"))
    source = CarriedToolCompactSource(tuple(records), (), compact_tool_refs(records), (), ir, ())
    context = AppliedCompactContext(
        thread.thread_id, THREAD_COMPACT_SCOPE, resolve_compact_summary_view(agent, thread, THREAD_COMPACT_SCOPE),
    )
    with _provider(protocol, complete_text=_valid_live_handoff("wire-active")) as (url, requests):
        agent.backend = backend_type(BackendOptions(
            api_base=url, api_key="localhost-test-key", model_name="fixture-summary",
            max_tokens=128, stream_enabled=False,
        ))
        outcome = compact_carried_active_turn_archive(
            agent,
            store,
            thread,
            records,
            ActiveTurnArchiveCompactRequest(
                task_attributes={
                    CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR: True,
                    "conversation_thread_id": thread.thread_id,
                },
                request_id="r2-wire-active",
                attempt_id="r2-wire-active-attempt",
                task_prompt="继承已有工具结果，继续核对。",
                tool_source=source,
                compact_context=context,
                request_projector=lambda summary, *_: ConversationCompactProjection(estimate_tokens(summary), summary),
                projected_tokens_before=estimate_tokens(records),
            ),
        )
    assert outcome.compacted
    assert store.threads.require(thread.thread_id).compact_generation == 1
    assert len(requests) == 1
    text = _single_user_text(requests[0][1], protocol)
    _, end, total, history = segment_part(text)
    assert end == total and "tool_use" in history and "tool_result" in history
    assert "非归档预览：保留真实工具结果原文。" in history and "result-1" in history
    assert text.index("历史 JSON 连续片段结束") < text.index("摘要规则：")


def test_independent_source_floor_respects_calibration_formula_boundary():
    request = _request("held source " * 1000)
    source_chars = len(json.dumps(request.messages, ensure_ascii=False))
    raw_cache_tokens = compact_request_tokens(request)
    assert (source_chars + 2) // 3 < raw_cache_tokens
    calibration = CompactRequestCalibration(raw_cache_tokens, 128)
    sends = []

    def generate(prompt, **kwargs):
        sends.append((prompt, kwargs))
        return ModelResponse("完整摘要", "fixture")

    request.agent.backend.generate = generate
    result = generate_bounded_compact_response(
        request, calibration=calibration, preserve_complete_fallback=True,
        attempt_budget=CompactAttemptBudget(1, {}),
    )
    assert result.text == "完整摘要" and len(sends) == 1
    final, kwargs = sends[0]
    assert kwargs["tools"] == []
    start, end, total, history = segment_part(final)
    assert start == 0 and end == total and json.loads(history) == request.messages


def _image_transcript():
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK8sAAAAASUVORK5CYII="}}
    return [{"role": "user", "content": [{"type": "text", "text": "核对这张图片"}, image]}]


@pytest.mark.parametrize("protocol,backend_type", [("anthropic", AnthropicCompatibleBackend),
                                                 ("chat", OpenAICompatibleBackend),
                                                 ("responses", OpenAIResponsesBackend)])
@pytest.mark.parametrize("prefix", [True, False])
def test_truncated_multimodal_retry_sends_identical_image_with_tools_disabled(protocol, backend_type, prefix):
    messages = _image_transcript()
    complete = _reply(protocol, complete=True, complete_text="完整图像摘要")
    truncated = _reply(protocol, complete=False, complete_text="")
    budget = CompactAttemptBudget(2, {})
    with _provider(protocol, replies=[truncated, complete]) as (url, requests):
        backend = backend_type(BackendOptions(api_base=url, api_key="local-test", model_name="fixture",
                                              max_tokens=128, stream_enabled=False))
        tools = [{"name": "read_file", "description": "测试工具", "input_schema": {"type": "object"}}]
        request = replace(_request(""), messages=None if prefix else messages, tools=tools)
        request.agent.backend = backend
        request.agent.config.model_context_window_tokens = 65_536
        source = CompactMessageSource(lambda: iter(messages), preserve_prefix=True) if prefix else None
        response = generate_bounded_compact_response(request, message_source=source, attempt_budget=budget,
                                                     preserve_complete_fallback=True)
    assert response.text == "完整图像摘要" and len(requests) == 2
    assert budget.consumed_by_stage == {"cached": 1, "auxiliary": 1}
    first, retry = (data for _, data in requests)
    assert first["tools"] == retry["tools"]
    assert retry["tool_choice"] in ("none", {"type": "none"})
    history = "input" if protocol == "responses" else "messages"
    source = messages[0]["content"][-1]["source"]
    for payload in (first, retry):
        blocks = [block for item in payload[history] for block in item.get("content", []) if isinstance(block, dict)]
        if protocol == "anthropic":
            assert [block["source"] for block in blocks if block["type"] == "image"] == [source]
        else:
            urls = [block["image_url"] for block in blocks if block["type"] in {"input_image", "image_url"}]
            assert [(v["url"] if isinstance(v, dict) else v) for v in urls] == ["data:image/png;base64," + source["data"]]
    assert messages == _image_transcript()


@pytest.mark.parametrize("failure,expected_requests", [("empty", 3), ("tool", 2), ("truncated", 3), ("repaired", 2)])
def test_frozen_image_prefix_retries_or_recovers_from_archived_rows(tmp_path, failure, expected_requests):
    from agent_py_agent.agent.conversation.compact import _CompactSummaryCall, _summarize
    from agent_py_agent.agent.conversation.compact_provider_surface import (
        ConversationCompactProviderSurface,
    )
    from agent_py_agent.agent.conversation.input_media import (
        import_input_media_bytes,
        input_media_blocks,
    )
    from agent_py_agent.agent.conversation.native_history import (
        CANONICAL_NATIVE_MESSAGES_METADATA_KEY,
        canonical_native_messages_envelope,
    )

    store = ConversationStore(tmp_path / "transcript")
    thread = store.threads.get_or_create({"canonical_user_id": "media-test"})
    messages = _image_transcript()
    image_bytes = base64.b64decode(messages[0]["content"][-1]["source"]["data"])
    ref = import_input_media_bytes(image_bytes, tmp_path / "media", name="fixture.png")
    description = "原始记录的附件描述"
    native = [{"role": "user", "content": [{"type": "text", "text": description}, *input_media_blocks([ref])]}]
    row = store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": description, "metadata": {
        CANONICAL_NATIVE_MESSAGES_METADATA_KEY: canonical_native_messages_envelope(native)}})
    prefix = CompactMessageSource(lambda: iter(messages), preserve_prefix=True)
    surface = ConversationCompactProviderSurface("主缓存前缀", ({"name": "read_file"},), "摘要", transcript_prefix=lambda _: prefix)
    failures = {
        "empty": {"content": [{"type": "text", "text": ""}], "stop_reason": "end_turn"},
        "tool": {"content": [{"type": "tool_use", "id": "fixture", "name": "read_file", "input": {}}], "stop_reason": "tool_use"},
        "truncated": _reply("anthropic", complete=False, complete_text=""),
    }
    replies = ([failures["truncated"]] if failure == "repaired" else [failures[failure]] * 2) + [_reply("anthropic", complete=True, complete_text="归档来源摘要")]
    with _provider("anthropic", replies=replies) as (url, requests):
        agent = _request("").agent
        agent.config.model_context_window_tokens = 65_536
        agent.backend = AnthropicCompatibleBackend(BackendOptions(api_base=url, api_key="local-test", model_name="fixture",
                                                                   max_tokens=128, stream_enabled=False))
        result = _summarize(agent, "", {}, [row], call=_CompactSummaryCall(
            provider_surface=surface, preserve_complete_fallback=True, media_policy="archived_refs"))
    assert len(requests) == expected_requests
    source = messages[0]["content"][-1]["source"]
    for _, payload in requests[:2]:
        assert any(block.get("source") == source for item in payload["messages"] for block in item["content"]
                   if isinstance(block, dict))
    if failure == "tool":
        assert row.content in result
    elif failure == "repaired":
        assert "归档来源摘要" in result
    else:
        assert "归档来源摘要" in result
        archive = json.dumps(requests[2][1], ensure_ascii=False)
        assert row.content in archive and f"sha256:{ref['sha256'][:12]}" in archive
        assert source["data"] not in archive and ref["path"] not in archive
    assert messages == _image_transcript() and store.threads.require(thread.thread_id).compact_generation == 0


@pytest.mark.parametrize("handoff,code", [(False, "COMPACT_SUMMARY_TRUNCATED"), (True, "COMPACT_EMPTY_SUMMARY")])
def test_multimodal_retry_rejects_incomplete_summary_or_invalid_handoff(handoff, code):
    messages = _image_transcript()
    truncated = _reply("anthropic", complete=False, complete_text="")
    invalid = _reply("anthropic", complete=True, complete_text="缺少交接字段")
    budget = CompactAttemptBudget(2, {})
    with _provider("anthropic", replies=[truncated, invalid if handoff else truncated]) as (url, requests):
        request = replace(_request(""), messages=messages)
        request.agent.backend = AnthropicCompatibleBackend(BackendOptions(
            api_base=url, api_key="local-test", model_name="fixture", max_tokens=128, stream_enabled=False))
        with pytest.raises(ConversationCompactError) as caught:
            generate_bounded_compact_response(request, preserve_complete_fallback=True, attempt_budget=budget,
                                              handoff_validator=(lambda _: (False, "HANDOFF_INCOMPLETE")) if handoff else None)
    assert caught.value.code == code
    assert len(requests) == 2 and budget.consumed_by_stage == {"cached": 1, "auxiliary": 1}
    assert messages == _image_transcript()
