"""60TUI Phase 2 items 2.5 and 2.7, using allowlisted files only.

2.7: a conversation compaction never commits an empty summary. The previous checkpoint is kept. The
trigger fires before the next model call, and the summary call runs under the request deadline.
2.5: context preparation only observes history. An independent maintenance tick repairs the original rows and
dedupe index. A request loaded before a canonical revision change must reload before its first append.
"""
from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_call_archive_record as archive_module
from agent_py_agent.agent.agent_core.model.context_pressure import (
    model_visible_context_budget,
    preflight_context_pressure_response,
)
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.http import stream_call_deadline
from agent_py_agent.agent.backends.request_scope import (
    provider_request_budget,
    provider_request_deadline,
)
from agent_py_agent.agent.backends.tool_ir import AssistantTurn
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    _CompactSummaryCall,
    _finish_summary,
    _SummaryFinish,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.conversation.observation_index import ObservationIndexIncomplete
from agent_py_agent.agent.gateway_parts import request_context, request_history
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending
from agent_py_agent.agent.gateway_parts.request_history import append_gateway_conversation_message
from agent_py_agent.agent.memory_archive import estimate_tokens
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_history_call,
    canonical_history_result,
    make_test_protocol_snapshot,
)
from agent_py_agent.tests.test_gateway_compact_recovery import _history_request
from agent_py_agent.tests.test_gateway_conversation_compact import (
    _agent,
    _context,
    _EmptySummaryBackend,
    _request,
    _SummaryBackend,
)

_BLANK_SUMMARIES = ("", "   \n\t  ")


# ---------------------------------------------------------------------------------------------------------------
# 2.7 compaction
# ---------------------------------------------------------------------------------------------------------------


# LLM: 只构造收尾所需的最小 agent；不连真实模型，正文只是本用例的固定样本。
# 函数用途: 生成会话压缩收尾 _SummaryFinish 的测试输入。
def _finish(call: _CompactSummaryCall) -> _SummaryFinish:
    agent = SimpleNamespace(config=SimpleNamespace(model_context_window_tokens=100_000),
                            backend=None, tools=SimpleNamespace(tools={}))
    rows = [MessageLogEntry(message_id="m-1", thread_id="t-1", role="user", content="保留端口 8080。")]
    return _SummaryFinish(agent, "旧摘要：端口 8080。", {}, rows, rows, "", "", call)


# LLM: 普通压缩的有界机械包会截断原文，属于降级摘要；空或只有空白的模型正文必须抛 typed 失败而不是给出可提交文本。
# 函数用途: 验证会话压缩收尾把空/空白摘要判为 COMPACT_EMPTY_SUMMARY 失败。
@pytest.mark.parametrize("blank", _BLANK_SUMMARIES)
def test_blank_conversation_summary_is_a_typed_failure(blank: str) -> None:
    with pytest.raises(ConversationCompactError) as caught:
        _finish_summary(_finish(_CompactSummaryCall()), blank)
    assert caught.value.code == "COMPACT_EMPTY_SUMMARY"


# LLM: 严格恢复的完整回退无损（原样附上一代摘要与全部原文），仍交原容量门裁决；它不是降级摘要，行为不变。
# 函数用途: 验证完整回退在空白摘要下仍保留旧摘要与本次原文。
def test_complete_fallback_still_carries_every_original_row() -> None:
    summary = _finish_summary(_finish(_CompactSummaryCall(preserve_complete_fallback=True)), "  \n ")
    assert summary.startswith("[conversation-compact-mechanical-fallback]")
    assert "旧摘要：端口 8080。" in summary and "user: 保留端口 8080。" in summary


# LLM: 用真实 Gateway 落账写两条长消息，让强制压缩有可摘要的来源；返回落账后的线程快照。
# 函数用途: 准备一个带可压缩历史的测试线程。
def _seeded_thread(agent, request_id: str):
    context = _context(agent, _request("ou_empty_compact"), request_id, "开始")
    for role, content in (
        ("user", "继续紫藤项目，保留端口 8080。" + " 详细背景记录。" * 400),
        ("assistant", "已经检查项目，下一步运行测试。" + " 详细过程记录。" * 400),
    ):
        assert append_gateway_conversation_message(
            agent, {"metadata": {"channel": "feishu"}}, context,
            request_id=f"{request_id}-{role}", role=role, content=content,
        )
    thread = agent.conversation_store.threads.load(context.thread_id)
    assert thread is not None
    return thread


# LLM: 失败后线程必须与压缩前同一检查点：代次、检查点与摘要不动，没有机械回退文本，失败记进熔断账一次。
# 函数用途: 断言一次失败的压缩保留了上一检查点。
def _assert_previous_checkpoint_kept(agent, before) -> None:
    kept = agent.conversation_store.threads.require(before.thread_id)
    assert kept.compact_generation == before.compact_generation
    assert kept.compact_checkpoint_id == before.compact_checkpoint_id
    assert kept.summary == before.summary
    assert "[conversation-compact-mechanical-fallback]" not in kept.summary
    assert kept.compact_consecutive_failures == before.compact_consecutive_failures + 1


# LLM: 替身只把父 fake 的响应改成"只有思考、被截断、正文为空"的形状（摘要链不重发这种响应），不代表真实供应商。
# 类用途: 返回思考截断的空摘要响应，驱动收尾直接面对空正文。
class _ThinkingTruncatedSummaryBackend(_EmptySummaryBackend):
    # LLM: 保留父 fake 的请求记录，只替换响应形状；正文恒为空。
    # 函数用途: 返回一份思考截断的空摘要响应。
    def generate(self, prompt: str, **kwargs) -> ModelResponse:
        response = replace(
            _SummaryBackend.generate(self, prompt, **kwargs), text="", truncated=True, stop_reason="max_tokens",
            runtime_status="unfinished", runtime_reason="MODEL_RESPONSE_TRUNCATED", turn_end_reason="max-tokens",
            assistant_content_blocks=[{"type": "thinking", "thinking": "PRIVATE-THINKING", "signature": "SIG"}],
        )
        self.responses.append(response)
        return response


# LLM: 完成但空、只有空白或思考截断的摘要响应永远是失败，上一检查点原样保留、失败记熔断账。持续空/空白答在基线上已由
#   尝试预算收口（COMPACT_EMPTY_BUDGET_EXHAUSTED，本用例守住它）；思考截断的空答不重发，基线会提交有界机械回退
#   （降级摘要），现在由收尾判 COMPACT_EMPTY_SUMMARY。
# 函数用途: 验证真实压缩管线遇到空摘要时失败并保留上一检查点。
@pytest.mark.parametrize(("shape", "expected_code"), [
    ("", "COMPACT_EMPTY_BUDGET_EXHAUSTED"),
    ("  \n\t ", "COMPACT_EMPTY_BUDGET_EXHAUSTED"),
    ("thinking_truncated", "COMPACT_EMPTY_SUMMARY"),
])
def test_empty_compact_response_fails_and_keeps_previous_checkpoint(tmp_path, shape, expected_code) -> None:
    agent = _agent(tmp_path, context_tokens=20_000)
    backend = (_ThinkingTruncatedSummaryBackend() if shape == "thinking_truncated"
               else _EmptySummaryBackend((shape,) * 16))
    agent.backend = backend
    thread = _seeded_thread(agent, "gw-empty")

    with pytest.raises(ConversationCompactError) as caught:
        prepare_conversation_context(agent, agent.conversation_store, thread,
                                     options=ConversationCompactOptions(current_prompt="继续", force=True))

    assert caught.value.code == expected_code
    assert backend.calls >= 1 and all(not response.text.strip() for response in backend.responses)
    _assert_previous_checkpoint_kept(agent, thread)


# LLM: 宿主注入的摘要器给出空白正文同样是失败：在计量与提交前拒绝，检查点不动。
# 函数用途: 验证任意摘要器的空白摘要都不会被提交。
def test_injected_blank_summarizer_never_replaces_the_checkpoint(tmp_path) -> None:
    agent = _agent(tmp_path, context_tokens=20_000)
    agent.backend = _SummaryBackend()
    thread = _seeded_thread(agent, "gw-injected")

    with pytest.raises(ConversationCompactError) as caught:
        prepare_conversation_context(
            agent, agent.conversation_store, thread,
            options=ConversationCompactOptions(current_prompt="继续", force=True),
            summarizer=lambda _agent, _previous, _evidence, _rows, *, call: " \n\t ",
        )

    assert caught.value.code == "COMPACT_EMPTY_SUMMARY"
    assert agent.backend.calls == 0
    _assert_previous_checkpoint_kept(agent, thread)


_TOOL_TEXT = "这是一段很长的报告正文，用来把上下文推过压缩触发线。" * 600


# LLM: 与 test_tool_output_headroom_externalize 同一最小 agent 形状：90% 触发线、非 HTTP 后端（无输出预留）、配置阈值关掉。
# 函数用途: 生成指定窗口的原生工具测试 agent。
def _native_agent(window: int) -> SimpleNamespace:
    config = AgentConfig(
        auto_save_memory=True, enable_tools=True, model_name="native-test-model",
        memory_compact_trigger_percent=90, model_context_window_tokens=window,
        tool_output_externalize_min_chars=200_000, tool_output_preview_chars=200,
    )
    return SimpleNamespace(config=config, backend=SimpleNamespace(context_window_tokens=window, name="anthropic_compatible"))


# LLM: 只含原生协议预检需要的字段；IR 由用例按真实追加顺序填入。
# 函数用途: 生成一次活动回合的工具循环参数替身。
def _native_params() -> SimpleNamespace:
    return SimpleNamespace(
        context_scope="conversation", tool_protocol_snapshot=make_test_protocol_snapshot(source_protocol="native"),
        live_archive_state={}, tool_context=[], tool_ir_history=[], request_id="req-60tui", task_id="task-60tui",
        tool_runtime_snapshot=None,
    )


# LLM: 工具结果归档写进用例临时目录；原生工具清单置空，只计量 IR 与提示。
# 函数用途: 把工具输出归档根与原生工具解析隔离到本用例。
@pytest.fixture
def _archive_root(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(archive_module, "_tool_output_archive_root", lambda *_args: tmp_path)
    monkeypatch.setattr("agent_py_agent.agent.agent_core.model.context_pressure.resolve_native_tools", lambda _a, _p: [])
    return tmp_path


# LLM: 一条留在正文里的大结果把上下文推过软触发线（未到硬上限，不外置）；结果进入 IR 后，下一次模型调用前的统一
#   预检据完整计量返回 context_overflow（先压缩、不发送），所以发出的模型输入不会越过窗口。
# 函数用途: 验证大工具结果追加后，触发在下一次模型调用之前生效。
def test_large_tool_result_append_triggers_compaction_before_the_next_model_call(_archive_root) -> None:
    result_tokens = estimate_tokens(_TOOL_TEXT)
    window = result_tokens * 100 // 95
    agent, params = _native_agent(window), _native_params()
    call = canonical_history_call("read_file", {"path": "report.txt"}, call_id="call-big",
                                  run_id="run-1", turn_id="turn-1", attempt_id="attempt-1")
    budget = model_visible_context_budget(agent, params)
    assert budget.current_tokens + result_tokens >= budget.compact_trigger_tokens
    assert budget.current_tokens + result_tokens < window, "用例只越软线，不触硬上限外置"

    projection = archive_module.archive_tool_output_projection(
        agent, params, call, ToolHandlerOutcome(tool="read_file", ok=True, output=_TOOL_TEXT),
    )
    assert projection.metadata["archive_output_record"]["output_externalized"] is False
    params.tool_ir_history.extend([AssistantTurn(tool_calls=[call]), canonical_history_result(call, _TOOL_TEXT)])

    response = preflight_context_pressure_response(SimpleNamespace(agent=agent, params=params, prompt="继续",
                                                                   tool_rounds=1))

    assert response is not None and response.runtime_status == "context_overflow"


# LLM: 替身记录每次摘要调用时 HTTP 传输会冻结的期限（stream_call_deadline 与请求作用域期限取小）；正文沿父 fake。
# 类用途: 观察压缩摘要的供应商调用实际落在哪个请求期限之下。
class _DeadlineRecordingBackend(_SummaryBackend):
    # LLM: 只多一张期限记录表，不改父 fake 的请求捕获。
    # 函数用途: 初始化期限记录。
    def __init__(self) -> None:
        super().__init__()
        self.deadlines: list[tuple[float, float | None]] = []

    # LLM: 有流式选项时按真实传输的 stream_call_deadline 冻结；没有时读作用域期限（传输同一来源）。
    # 函数用途: 记录本次摘要调用的有效期限后返回父 fake 的固定摘要。
    def generate(self, prompt: str, **kwargs) -> ModelResponse:
        options = kwargs.get("request_options")
        effective = stream_call_deadline(options) if options is not None else provider_request_deadline()
        self.deadlines.append((time.monotonic(), effective))
        return super().generate(prompt, **kwargs)


# LLM: 压缩摘要调用在请求自己的 provider 作用域内发出：传输层冻结的期限就是请求剩余期限（既有 request_scope 管道，
#   不另设期限）；作用域外没有请求期限。
# 函数用途: 验证压缩摘要的供应商调用共享所在请求的截止时间。
def test_compaction_provider_call_runs_under_the_request_deadline(tmp_path) -> None:
    agent = _agent(tmp_path, context_tokens=20_000)
    backend = _DeadlineRecordingBackend()
    agent.backend = backend
    thread = _seeded_thread(agent, "gw-deadline")

    with provider_request_budget(30.0):
        result = prepare_conversation_context(agent, agent.conversation_store, thread,
                                              options=ConversationCompactOptions(current_prompt="继续", force=True))

    assert result.compacted is True and backend.deadlines
    assert all(deadline is not None and 0 < deadline - at <= 30.0 for at, deadline in backend.deadlines)


# ---------------------------------------------------------------------------------------------------------------
# 2.5 request context
# ---------------------------------------------------------------------------------------------------------------

# 用例等待后台执行者或请求返回的上限（秒）；正常路径毫秒级完成，只为失败时不挂死测试进程。
_WAIT_SECONDS = 20.0
# 后台执行者线程名，与 request_context._schedule_history_repair 起的线程同名。
_WORKER = "gateway-history-repair"


# LLM: 与生产同一入口加载上下文；只读请求字段来自 fixture，不另造宿主。
# 函数用途: 按真实请求加载一次会话上下文。
def _load(fixture, *, defer: bool = True):
    context = fixture.context
    return request_context.gateway_conversation_context(request_context.GatewayConversationLoadRequest(
        fixture.agent, context.request, context.request_id, context.request["prompt"], allow_history_defer=defer))


# LLM: 两种真实待补交来源：生产写入口落的 message_repairs 旧格式包，以及已导入账本 repairs 表但尚未写回原文的行
#   （上一片导入后因索引未追平或预算用完而停下时就是这种状态）。正文带唯一标记，便于核对它是否进了已加载上下文。
# 函数用途: 为线程排一条待补交的旧回复，返回其正文。
def _queue_repair(fixture, kind: str = "legacy_file", request_id: str = "lost-reply") -> str:
    content = f"补交的旧回复-{kind}"
    if kind == "legacy_file":
        request_history._queue_gateway_conversation_repair(
            fixture.agent, {}, SimpleNamespace(thread_id=fixture.thread_id),
            request_id=request_id, role="assistant", content=content)
        return content
    payload = {"thread_id": fixture.thread_id, "role": "assistant", "content": content, "channel": "chat",
               "channel_message_id": "", "metadata": {
                   "gateway_request_id": request_id, "conversation_request_id": request_id, "repair": True,
                   "assistant_part_id": "final", "gateway_repair_queued_at_ns": time.time_ns()}}
    ledger = GatewayHistoryLedger(fixture.agent.conversation_store)
    with ledger.connection() as conn:
        ledger.import_repair(conn, f"{request_id}-assistant.json", payload, time.time_ns())
    return content


# LLM: 按冻结的历史来源解析本轮模型可见的 (role, content)，不另读原文。
# 函数用途: 返回已加载上下文里所有历史正文。
def _loaded_contents(conversation) -> list[str]:
    from agent_py_agent.agent.conversation.history_seed import history_source_text_messages

    source = conversation.history_source
    return [content for _role, content in (history_source_text_messages(source) if source is not None else ())]


# 函数用途: 返回线程原文里正文等于 content 的行数。
def _transcript_count(fixture, content: str) -> int:
    rows = fixture.agent.conversation_store.messages.recent(fixture.thread_id, limit=200)
    return sum(row.content == content for row in rows)


# LLM: 与生产首次模型调用前同一入口落用户消息（可延期），让落账片的原有检测决定放行、延期或重载。
# 函数用途: 用给定上下文落一条用户消息。
def _append_user(fixture, conversation, content: str = "新的用户消息") -> bool:
    context = fixture.context
    return append_gateway_conversation_message(
        fixture.agent, context.request, conversation, request_id=context.request_id,
        role="user", content=content, defer_index_pending=True)


def _drain_notices():
    for _ in range(12):
        if not request_context.maintain_gateway_history_repairs(limit=16):
            break
    assert request_context.history_repair_worker_idle(0)


@pytest.fixture
def _history(tmp_path):
    fixture = _history_request(tmp_path)
    _drain_notices()
    yield fixture


def test_verified_history_skips_repair_and_ledger_lock(_history, monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("上下文读取不得取得写锁或执行维修")

    monkeypatch.setattr(GatewayHistoryLedger, "connection", forbidden)
    monkeypatch.setattr(request_history, "_repair_gateway_conversation_messages", forbidden)
    conversation = _load(_history)
    assert conversation.history_repair_progress["verified_read_only"] is True
    assert all(reason["code"] != "history_repair_pending" for reason in conversation.partial_reasons)


@pytest.mark.parametrize("kind", ["legacy_file", "ledger_row"])
def test_queued_repairs_are_written_back_only_by_maintenance(_history, kind) -> None:
    content = _queue_repair(_history, kind)
    conversation = _load(_history)
    expected = "legacy_repairs_pending" if kind == "legacy_file" else "queued_repairs_pending"
    assert [reason["reason"] for reason in conversation.partial_reasons
            if reason["code"] == "history_repair_pending"] == [expected]
    assert content not in _loaded_contents(conversation)
    assert _transcript_count(_history, content) == 0
    _drain_notices()
    assert _transcript_count(_history, content) == 1
    with pytest.raises(GatewayHistoryPreparationPending) as deferred:
        _append_user(_history, conversation)
    assert deferred.value.retryable
    reloaded = _load(_history)
    assert reloaded.history_repair_progress["verified_read_only"] is True
    assert _loaded_contents(reloaded).count(content) == 1
    assert _append_user(_history, reloaded)
    assert _transcript_count(_history, content) == 1


def test_blocked_index_catch_up_never_blocks_context_preparation(_history, monkeypatch) -> None:
    entered, release = threading.Event(), threading.Event()
    original = GatewayHistoryLedger.catch_up

    def blocking(self, conn, thread, *, progress=None):
        entered.set()
        assert release.wait(_WAIT_SECONDS)
        return original(self, conn, thread, progress=progress)

    store = _history.agent.conversation_store
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        conn.execute("UPDATE coverage SET stamp=? WHERE thread=?", ("stale", _history.thread_id))
    monkeypatch.setattr(GatewayHistoryLedger, "catch_up", blocking)
    first = _load(_history)
    assert first.history_repair_progress["index_ready"] is False
    assert not entered.is_set()
    worker = threading.Thread(target=request_context.maintain_gateway_history_repairs)
    worker.start()
    try:
        assert entered.wait(_WAIT_SECONDS)
        started = time.monotonic()
        conversation = _load(_history)
        assert time.monotonic() - started < _WAIT_SECONDS / 2
        assert all(reason["code"] != "history_repair_pending" for reason in conversation.partial_reasons)
    finally:
        release.set()
        worker.join(_WAIT_SECONDS)
    assert _load(_history).history_repair_progress["index_ready"] is True


def test_stalled_repair_reports_partial_on_read_and_stops_maintenance(_history, monkeypatch) -> None:
    calls = []

    def stalled(self, conn, thread, *, progress=None):
        calls.append(thread)
        return False

    monkeypatch.setattr(GatewayHistoryLedger, "catch_up", stalled)
    _queue_repair(_history)
    conversation = _load(_history, defer=False)
    assert any(reason["code"] == "history_repair_pending" for reason in conversation.partial_reasons)
    assert calls == []
    _drain_notices()
    assert calls == [_history.thread_id]


def test_background_repair_is_single_flight_per_thread(_history, monkeypatch) -> None:
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow(store, thread_id):
        calls.append(thread_id)
        entered.set()
        assert release.wait(_WAIT_SECONDS)
        return {"legacy_complete": True, "index_ready": True, "repairs_remaining": False,
                "repair_error": False}

    monkeypatch.setattr(request_context, "_catch_up_history_index", slow)
    store = _history.agent.conversation_store
    assert request_context._schedule_history_repair(store, _history.thread_id)
    worker = threading.Thread(target=request_context.maintain_gateway_history_repairs)
    worker.start()
    try:
        assert entered.wait(_WAIT_SECONDS)
        assert request_context._schedule_history_repair(store, _history.thread_id)
        assert request_context.maintain_gateway_history_repairs() == 0
    finally:
        release.set()
        worker.join(_WAIT_SECONDS)
    assert calls.count(_history.thread_id) == 1


def test_background_repair_yields_between_progressing_slices(_history, monkeypatch) -> None:
    calls = []

    def progressing(store, thread):
        calls.append(thread)
        cursor = len(calls)
        return {"cursor_before": cursor - 1, "cursor_after": cursor, "source_end": 4,
                "legacy_complete": True, "index_ready": cursor >= 4, "repairs_remaining": False,
                "repair_error": False}

    monkeypatch.setattr(request_context, "_catch_up_history_index", progressing)
    assert request_context._schedule_history_repair(_history.agent.conversation_store, _history.thread_id)
    for expected_slices in range(1, 5):
        assert request_context.maintain_gateway_history_repairs() == 1
        assert len(calls) == expected_slices
    assert request_context.maintain_gateway_history_repairs() == 0


# LLM: 状态查询式的 preflight（只解析线程身份）绝不排队或运行修复与追平，即使线程有待补交修复。
# 函数用途: 验证只读预检不触发历史修复。
def test_preflight_never_schedules_history_repair(_history, monkeypatch) -> None:
    repairs: list[str] = []
    monkeypatch.setattr(request_history, "repair_gateway_conversation_messages",
                        lambda *args, **kwargs: repairs.append(threading.current_thread().name))
    monkeypatch.setattr(GatewayHistoryLedger, "catch_up",
                        lambda self, conn, thread, *, progress=None: repairs.append(threading.current_thread().name))
    _queue_repair(_history)
    context = _history.context

    preflight = request_context.preflight_gateway_conversation(request_context.GatewayConversationLoadRequest(
        _history.agent, context.request, context.request_id, context.request["prompt"]))

    assert preflight.thread_id == _history.thread_id
    assert request_context.history_repair_worker_idle(0.5) and repairs == []


# LLM: 观察索引未追平时，报告须带结构化原因码与索引工作计数；会话上下文把它投影成部分覆盖原因（含错误类型），
#   日志与调用方都能区分降级上下文，而不只看到来源名。
# 函数用途: 验证观察仓部分覆盖原因可被请求上下文结构化复原。
def test_observation_partial_coverage_carries_structured_reason(_history, monkeypatch) -> None:
    store = _history.agent.conversation_store

    # LLM: 只抛 typed 未追平错误，不改索引文件。
    # 函数用途: 模拟观察索引恢复游标未追平。
    def partial(*_args, **_kwargs):
        raise ObservationIndexIncomplete("observation pending coverage is partial; retry continues its cursor")

    monkeypatch.setattr(store.observations._index, "pending", partial)
    events, errors = store.observations.unhandled_requiring_main_report(_history.thread_id)
    assert events == [] and len(errors) == 1
    error = errors[0]
    assert error["coverage"] == "partial" and error["reason_code"] == "ObservationIndexIncomplete"
    assert error["error_type"] == "ObservationIndexIncomplete"

    reasons = request_context._partial_coverage_reasons([error, {"code": "task_context_window", "coverage": {}}])
    code = str(error.get("code") or error.get("error_code") or error.get("category") or "")
    assert reasons == ({"source": "conversation.observations.thread_pending", "code": code,
                        "error_type": "ObservationIndexIncomplete", "coverage": "partial",
                        "reason_code": "ObservationIndexIncomplete"},)
