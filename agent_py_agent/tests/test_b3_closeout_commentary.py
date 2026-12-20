from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.subagent.run_flow import _open_subagent_transcript_sink
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.backends.reasoning_control import (
    EmptyThinkPrefixStripper,
    strip_empty_think_prefix,
)
from agent_py_agent.agent.conversation.agent_thread import (
    AgentThreadTurnInput,
    append_subagent_thread_result,
    ensure_subagent_thread,
)
from agent_py_agent.agent.conversation.agent_transcript import read_agent_transcript_events
from agent_py_agent.agent.conversation.display_checkpoint import display_checkpoint_events
from agent_py_agent.agent.conversation.history_display import conversation_history_display_events
from agent_py_agent.agent.conversation.history_page import history_group_identity
from agent_py_agent.agent.conversation.store import ConversationStore


@pytest.mark.parametrize(("raw", "expected"), [
    ("第一行\n正文\r\n</think> \r\n \t", "第一行\n正文"),
    ("</think>", ""),
    ("正文\n</think>\n后续说明", "正文\n</think>\n后续说明"),
    ("正文\n</thin", "正文\n</thin"),
    ("正文\n<think>真实思考\n</think>", "正文\n<think>真实思考\n</think>"),
    ("正文：<think>示例</think>\n</think>", "正文：<think>示例</think>"),
    ("```xml\n</think>", "```xml\n</think>"),
    ("~~~~xml\n~~~\n</think>", "~~~~xml\n~~~\n</think>"),
    ("~~~xml\n</think>\n~~~\n</think>", "~~~xml\n</think>\n~~~"),
    ("正文\n> </think>", "正文\n> </think>"),
    ("正文\n    </think>", "正文\n    </think>"),
    ("正文引用 `</think>`", "正文引用 `</think>`"),
    ("正文\n\"</think>\"", "正文\n\"</think>\""),
    ("合法正文</think>", "合法正文</think>"),
])
def test_think_tail_parity_across_every_split(raw, expected):
    assert strip_empty_think_prefix(raw) == expected
    for split in range(len(raw) + 1):
        stripper = EmptyThinkPrefixStripper()
        assert stripper.feed(raw[:split]) + stripper.feed(raw[split:]) + stripper.finish() == expected


def test_think_tail_releases_body_without_waiting_for_a_newline():
    stripper = EmptyThinkPrefixStripper()
    assert stripper.feed("普通正文") == "普通正文"
    assert stripper.feed("\n</t") == ""
    assert stripper.feed("hink> ") == ""
    assert stripper.finish() == ""


@pytest.mark.parametrize("stream", [False, True])
def test_openai_http_codec_hides_split_orphan_without_dropping_native_thinking(stream):
    parts = ["<th", "ink>\n</thi", "nk>\n\n回复正常正文", "\r", "\n</", "thi", "nk>\n"]
    reasoning = "独立原生思考"

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.end_headers()
            if stream:
                deltas = [{"reasoning_content": reasoning}, *({"content": part} for part in parts)]
                for delta in deltas:
                    frame = json.dumps({"choices": [{"delta": delta}]})
                    self.wfile.write(f"data: {frame}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
            else:
                self.wfile.write(json.dumps({"choices": [{"message": {"reasoning_content": reasoning,
                    "content": "".join(parts)}, "finish_reason": "stop"}]}).encode())

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            backend = OpenAICompatibleBackend(BackendOptions(
                api_base=f"http://127.0.0.1:{server.server_port}/v1", api_key="test-key",
                model_name="test-model", max_tokens=2048, stream_enabled=stream,
            ))
            chunks = []
            response = backend.generate("请回应", on_chunk=chunks.append if stream else None)
        finally:
            server.shutdown()
            thread.join(timeout=2)

    assert response.text == "回复正常正文"
    assert response.assistant_content_blocks == [
        {"type": "thinking", "thinking": reasoning},
        {"type": "text", "text": "回复正常正文"},
    ]
    if stream:
        assert "".join(chunks) == response.text


@pytest.fixture
def child(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    agent = SimpleNamespace(conversation_store=store, subagents=SimpleNamespace(
        conversation_store=store, owner_home_dir=str(tmp_path)))
    task = SimpleNamespace(id="test-child", agent_thread_id="thread-test-child", depth=1, attributes={})
    thread = ensure_subagent_thread(agent.subagents, task)
    return agent, task, thread


def _tool_boundary(sink, sequence, raw):
    sink.write_model(raw[:-4])
    sink.write_model(raw[-4:])
    sink.write_progress({"tool": "read_file", "phase": "started", "round": sequence, "call_index": 0})


def test_same_source_8kb_commentary_publishes_one_history_row_and_display_block(child):
    agent, task, thread = child
    store = agent.conversation_store
    content = ("已核对文件来源，继续比较下一节。\n" * 170).rstrip()
    assert 7_000 < len(content.encode()) < 9_000
    turn = AgentThreadTurnInput("核对资料", "attempt-one", "attempt-one")
    sink = _open_subagent_transcript_sink(agent, task, thread, turn)
    sink.begin_model_attempt(1)
    for sequence in range(4):
        _tool_boundary(sink, sequence, f"{content}\n</think>")
    _tool_boundary(sink, 4, "补充核对已完成")
    sink.begin_model_attempt(2)
    _tool_boundary(sink, 0, content)
    sink.begin_active_turn_input(("steer-id",))
    _tool_boundary(sink, 1, content)
    final = SimpleNamespace(response="用户收到的终答", assistant_commentary_messages=sink.assistant_commentary_messages())
    append_subagent_thread_result(agent, task, attempt_id=turn.attempt_id, turn_id=turn.turn_id, result=final)
    sink.finish(final_text=final.response, publish_final=True)

    next_turn = AgentThreadTurnInput("继续", "attempt-one", "attempt-one-goal-1")
    next_sink = _open_subagent_transcript_sink(agent, task, thread, next_turn)
    next_sink.begin_model_attempt(1)
    _tool_boundary(next_sink, 0, content)
    rows = store.messages.recent(thread.thread_id, limit=0)
    source = [row for row in rows if row.role == "assistant" and row.metadata.get("process")]
    assert [row.content for row in source] == [content, "补充核对已完成", content, content, content]
    assert [row.metadata["conversation_request_id"] for row in source] == [turn.turn_id] * 4 + [next_turn.turn_id]
    assert all(row.metadata["agent_attempt_id"] == turn.attempt_id for row in source)
    live = read_agent_transcript_events(agent, run_id=task.id, after=0)["events"]
    history = store.messages.history_page_report(thread.thread_id)
    assert not history.errors
    durable = display_checkpoint_events(history.rows)
    recovered = conversation_history_display_events(history.rows)
    for events in (live, durable, recovered):
        commentary = [event["payload"] for event in events
                      if event["kind"] == "assistant_completed" and event["payload"].get("process")]
        assert [(row["canonical_message_id"], row["text"]) for row in commentary] == [
            (row.message_id, row.content) for row in source]
    assert [row["payload"]["text"] for row in live if row["kind"] == "assistant_completed"
            and not row["payload"]["process"]] == [final.response]
    assert [row["payload"]["text"] for row in recovered if row["kind"] == "assistant_completed"] == [
        content, "补充核对已完成", content, content, final.response, content,
    ]


def test_legacy_child_history_without_request_id_keeps_attempt_group():
    row = SimpleNamespace(metadata={"agent_attempt_id": "attempt-one"}, message_id="message")
    assert history_group_identity(row) == "attempt-one"


def test_distinct_committed_sources_publish_equal_text_and_exact_call_replay_is_idempotent(child):
    agent, task, thread = child
    sink = _open_subagent_transcript_sink(agent, task, thread, AgentThreadTurnInput("核对", "attempt-one"))
    for call_id in ("call-first", "call-first", "call-second"):
        sink.commit_model_response({"schema": "assistant_messages.v1", "source": {"call_id": call_id},
                                    "boundary": "tools", "messages": [{"text": "同一段可见文字"}]})
    rows = [row for row in agent.conversation_store.messages.recent(thread.thread_id, limit=0) if row.role == "assistant"]
    assert [row.content for row in rows] == ["同一段可见文字", "同一段可见文字"]
    assert rows[0].message_id != rows[1].message_id


def test_parallel_tool_commits_claim_same_source_before_transcript_io(child):
    agent, task, thread = child
    sink = _open_subagent_transcript_sink(agent, task, thread, AgentThreadTurnInput("核对", "attempt-one"))
    original_writer = sink._child_commentary_writer
    entered, release = threading.Event(), threading.Event()

    def blocked_writer(**values):
        entered.set()
        assert release.wait(timeout=15)
        return original_writer(**values)

    sink._child_commentary_writer = blocked_writer
    payload = {"schema": "assistant_messages.v1", "source": {"call_id": "call-shared"},
               "boundary": "tools", "messages": [{"text": "同一次调用确认的过程"}]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(sink.commit_model_response, payload)
        try:
            assert entered.wait(timeout=10)
            duplicate = pool.submit(sink.commit_model_response, payload)
            duplicate.result(timeout=10)
        finally:
            release.set()
        first.result(timeout=10)

    rows = [row for row in agent.conversation_store.messages.recent(thread.thread_id, limit=0) if row.role == "assistant"]
    events = read_agent_transcript_events(agent, run_id=task.id, after=0)["events"]
    assert len(rows) == 1
    assert [event["payload"]["canonical_message_id"] for event in events
            if event["kind"] == "assistant_completed"] == [rows[0].message_id]


def test_child_canonical_commentary_replayed_across_calls_displays_once(child):
    agent, task, thread = child
    row = agent.conversation_store.messages.append({"thread_id": thread.thread_id,
        "role": "assistant", "content": "已确认公开正文"})
    sink = _open_subagent_transcript_sink(agent, task, thread, AgentThreadTurnInput("核对", "attempt-one"))
    for call_id in ("call-first", "call-second"):
        sink.commit_model_response({"schema": "assistant_messages.v1", "source": {"call_id": call_id},
                                    "boundary": "tools", "messages": [{"text": row.content}],
                                    "canonical_message_id": row.message_id})
    events = read_agent_transcript_events(agent, run_id=task.id, after=0)["events"]
    assert [event["payload"]["canonical_message_id"] for event in events
            if event["kind"] == "assistant_completed"] == [row.message_id]


@pytest.mark.parametrize("parts", [
    ("开始核对。", "保留第二份材料，并引用 `</think>`。"),
    ("同一段可见文字。", "同一段可见文字。"),
    ("开始核对。\n\n", "保留第二份材料。"),
])
def test_tool_wait_native_parts_keep_one_complete_commentary_in_tui_history(tmp_path, parts):
    from agent_py_agent.agent.agent_core.tool_loop.tool_wait_input import reply_to_pending_input
    from agent_py_agent.agent.backends.assistant_messages import response_messages
    from agent_py_agent.agent.backends.base import ModelResponse
    from agent_py_agent.agent.backends.responses_wire import collect_response, response_fields
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
    from agent_py_agent.tests.test_assistant_message_phases import _message
    from agent_py_agent.tests.test_runtime_guidance import _tool_loop_params

    # 空终态 output 走生产收集器，保留 done 事件的真实编号与内容。
    frames = [{"type": "response.output_item.done", "output_index": index,
               "item": _message(part, "commentary", message_id=f"msg-{index}")}
              for index, part in enumerate(parts, start=2)]
    frames.append({"type": "response.completed", "response": {"status": "completed", "output": []}})
    response = ModelResponse(backend="fake_responses", **response_fields(
        collect_response(map(json.dumps, frames), None, None), "test-model"))
    assert [(row["message_id"], row["output_index"], row["text"]) for row in response_messages(response)] == [
        ("msg-2", 2, parts[0]), ("msg-3", 3, parts[1]),
    ]

    class Backend:
        name = "fake_responses"

        def generate(self, prompt, **kwargs):
            return response

    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path / "work")
    agent.backend = Backend()
    store = agent.conversation_store
    parent = store.threads.get_or_create({"channel": "chat", "channel_conversation_id": "wait-reply",
                                          "channel_user_id": "local"})
    task = SimpleNamespace(id="test-child", agent_thread_id="thread-test-child", depth=1,
                           attributes={"conversation_thread_id": parent.thread_id})
    child = ensure_subagent_thread(agent.subagents, task)
    turn = AgentThreadTurnInput("核对", "attempt-one", "attempt-one-goal-1")
    sink = _open_subagent_transcript_sink(agent, task, child, turn)

    def publish_twice(payload):
        sink.commit_model_response(payload)
        sink.commit_model_response(payload)

    params = _tool_loop_params(task_attributes={"conversation_thread_id": parent.thread_id},
                              effective_on_chunk=SimpleNamespace(commit_model_response=publish_twice))
    store.guidance.append_once({"target_type": "agent_run", "target_id": params.run_id,
        "message": "现在进展如何？", "metadata": {"kind": "active_turn_user_input",
            "thread_id": parent.thread_id, "expected_turn_id": params.request_id}}, dedupe_key="wait-reply-native")
    assert reply_to_pending_input(SimpleNamespace(agent=agent, params=params))
    assert [row["text"] for row in response_messages(response)] == list(parts)
    replies = [row for row in store.messages.recent(parent.thread_id, limit=20)
               if row.role == "assistant" and row.metadata.get("reply_is_interim")]
    assert len(replies) == 1 and replies[0].content == "".join(parts)

    live = read_agent_transcript_events(agent, run_id=task.id, after=0)["events"]
    history = store.messages.history_page_report(child.thread_id)
    assert not history.errors
    recovered = conversation_history_display_events(history.rows)
    block_id = f"{sink.request_id}:assistant:{replies[0].message_id}"
    expected = (block_id, replies[0].message_id, replies[0].content)
    for events in (live, display_checkpoint_events(history.rows), recovered):
        assert [(event["block_id"], event["payload"]["canonical_message_id"], event["payload"]["text"])
                for event in events if event["kind"] == "assistant_completed"] == [expected]

    runtime = TuiRuntime("tool-wait-commentary")
    runtime.publish_conversation_reset(child.thread_id)
    assert runtime.publish_background_transcript_events(live) > 0
    for mode in ("live", "history"):
        if mode == "history":
            runtime = TuiRuntime("reloaded-tool-wait-commentary")
            runtime.publish_conversation_reset(child.thread_id)
            runtime.publish_recovered_history([], display_events=recovered)
        assert [(block.block_id, block.text, block.metadata["process"])
                for block in runtime.store.snapshot().stable_blocks if block.role == "assistant"] == [
            (block_id, replies[0].content, True),
        ]


def test_indented_node_example_survives_committed_stream_and_display_history(child):
    agent, task, thread = child
    code = "    [节点:main:after-tools:1:0123456789abcdef0123456789abcdef]"
    sink = _open_subagent_transcript_sink(agent, task, thread, AgentThreadTurnInput("展示格式", "attempt-one"))
    sink.commit_model_response({"schema": "assistant_messages.v1", "source": {"call_id": "call-code"},
                                "boundary": "tools", "messages": [{"text": code}]})
    live = read_agent_transcript_events(agent, run_id=task.id, after=0)["events"]
    history = agent.conversation_store.messages.history_page_report(thread.thread_id)
    recovered = conversation_history_display_events(history.rows)
    for events in (live, recovered):
        assert [event["payload"]["text"] for event in events if event["kind"] == "assistant_completed"] == [code]


def test_marker_only_child_reply_keeps_public_operation_evidence(child):
    agent, task, _thread = child
    result = SimpleNamespace(response="[节点:main:after-tools:1:0123456789abcdef0123456789abcdef]",
        operation_verification={"schema": "operation_verification.v1", "status": "failed", "operation_count": 1,
                                "counts": {"not_started": 1}})
    row = append_subagent_thread_result(agent, task, attempt_id="attempt-one", result=result)
    assert row.content == ""
    assert row.metadata["operation_verification"]["status"] == "failed"
    assert row.metadata["operation_verification"]["counts"]["not_started"] == 1
    assert result.response.startswith("[节点:")
