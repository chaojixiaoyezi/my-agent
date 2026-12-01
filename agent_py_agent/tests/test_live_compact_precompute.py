"""运行中 Compact 的摘要调用计量与预先摘要。

经真实工具循环生命周期（execute_tool_loop）和每轮请求前的 Compact 预检（build_tool_loop_prompt）驱动；
只替换模型回合（在其中记录工具往返并预检）与摘要供应方。窗口 10000、触发线 90%：16 对工具往返越过
trigger_tokens - recent_tail_tokens（预先摘要起点）但低于触发线，18 对越过触发线。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import _tool_loop_service as service
from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.model.call_runtime import model_call_ledger
from agent_py_agent.agent.agent_core.tool_ir_history import drop_tool_call_pairs
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.tool_ir import (
    AssistantTurn,
    CompactionSummary,
    ToolResult,
    UserTurn,
)
from agent_py_agent.agent.concurrency.interrupt import (
    is_interrupted,
    register_interrupt_wakeup,
    set_interrupt,
)
from agent_py_agent.agent.conversation import task_rejected_actions
from agent_py_agent.agent.conversation.authority import CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE, CompactScope
from agent_py_agent.agent.conversation.compact_summary_view import (
    AppliedCompactContext,
    resolve_compact_summary_view,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.io import sqlite_scope
from agent_py_agent.agent.memory_archive import compact_semantic_summary
from agent_py_agent.tests.test_native_tool_ir_compact_and_orphan_sweep import (
    _ContextCompactionSink,
    _native_agent,
    _params,
    _record_large_write_calls,
    _valid_live_handoff,
)

# 测试内有界等待（秒），只防止实现缺陷时测试挂死。
_WAIT_S = 10.0


# LLM: 供应方替身：按调用序号返回六字段交接与用量；empty_calls 指定返回空正文的调用序号；mode 为 raise 时抛出、
#   empty 时一律空正文、block 时阻塞到本调用线程被中断（与真实后端由中断关闭连接同一合同）、hold 时首个请求等测试放行。
#   两种阻塞都不调用 on_chunk，相当于还没有可见正文的请求（推理阶段）。marker 非空时逐个请求记下请求里是否出现该文字。
# 类用途: 记录摘要请求并按场景给出成功、失败或可中断的阻塞回复。
class _Backend:
    name = "anthropic_compatible"

    def __init__(self, *, empty_calls: tuple[int, ...] = (), mode: str = "ok", marker: str = "") -> None:
        self.context_window_tokens = 10_000
        self.calls: list[int] = []
        self.empty_calls = set(empty_calls)
        self.mode = mode
        self.marker = marker
        self.saw_marker: list[bool] = []
        self.entered = threading.Event()
        self.interrupted = threading.Event()
        self.release = threading.Event()

    def generate(self, prompt, on_chunk=None, tools=None, messages=None, tool_choice=None, request_options=None):
        del on_chunk, tools, tool_choice, request_options
        self.calls.append(threading.get_ident())
        number = len(self.calls)
        if self.marker:
            self.saw_marker.append(self.marker in f"{prompt}\n{json.dumps(messages, default=str, ensure_ascii=False)}")
        if self.mode == "raise":
            raise RuntimeError("summary provider unavailable")
        if self.mode == "block":
            self._block_until_interrupted()
        if self.mode == "hold" and number == 1:
            # 首个请求停在这里，直到测试放行；用来让前台在触发线等到仍在运行的预先摘要。
            self.entered.set()
            if not self.release.wait(_WAIT_S):
                raise AssertionError("held summary request was never released")
        empty = self.mode == "empty" or number in self.empty_calls
        return SimpleNamespace(
            text="" if empty else _valid_live_handoff(str(number)),
            usage={"input_tokens": 1000 + number, "output_tokens": 70 + number},
        )

    # 函数用途: 阻塞到调用线程被中断后以中断结束本次请求。
    def _block_until_interrupted(self) -> None:
        self.entered.set()
        wake = threading.Event()
        with register_interrupt_wakeup(wake):
            while not is_interrupted():
                if not wake.wait(_WAIT_S):
                    raise AssertionError("blocked summary request was never interrupted")
        self.interrupted.set()
        raise InterruptedError("summary request interrupted")


# 类用途: 一次测试的会话存储、线程、agent 与本回合参数。
@dataclass
class _Case:
    agent: SimpleNamespace
    store: ConversationStore
    thread_id: str
    params: ToolLoopExecuteParams


# 函数用途: 在存储里取得（或创建）一个本地会话线程。
def _thread(store: ConversationStore, name: str):
    return store.threads.get_or_create({
        "canonical_user_id": "local/main", "channel": "test",
        "channel_conversation_id": name, "channel_user_id": "local/main",
    })


# 函数用途: 构造持久绑定到会话线程的本回合参数；with_context 时带线程范围的摘要视图。
def _run_params(agent, store: ConversationStore, thread_id: str, *, request_id: str = "r",
                with_context: bool = True) -> ToolLoopExecuteParams:
    context = AppliedCompactContext(
        thread_id=thread_id, scope=THREAD_COMPACT_SCOPE,
        view=resolve_compact_summary_view(agent, store.threads.require(thread_id), THREAD_COMPACT_SCOPE),
    ) if with_context else None
    return replace(
        _params(), request_id=request_id, save=True, effective_on_chunk=_ContextCompactionSink(),
        compact_context=context,
        task_attributes={CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR: True, "conversation_thread_id": thread_id},
    )


# 函数用途: 构造 10000 窗口、90% 触发线、持久会话线程上的原生工具回合。
def _case(tmp_path: Path, *, backend: _Backend | None = None, with_context: bool = True) -> _Case:
    root = tmp_path.resolve()
    store = ConversationStore(root / "conversations")
    thread = _thread(store, "precompute")
    agent = _native_agent(root)
    agent.backend = backend or _Backend()
    agent.config.model_context_window_tokens = 10_000
    agent.config.memory_compact_trigger_percent = 90
    agent.prompts = SimpleNamespace(build=lambda *_a, **_k: "base-prompt")
    agent.conversation_store = store
    agent.home_paths = SimpleNamespace(owner_compact_dir=root / "compact")
    return _Case(agent, store, thread.thread_id, _run_params(agent, store, thread.thread_id, with_context=with_context))


# LLM: 只替换模型回合：body 在真实循环生命周期内（入口登记、finally 收口）代替一次模型调用运行，随后回合结束。
# 函数用途: 在真实工具循环里执行 body，返回其结果；body 抛出的异常原样穿过循环。
def _run_in_tool_loop(monkeypatch, case: _Case, body):
    outcome: dict[str, object] = {}

    def model_turn(_agent, loop_params, _rounds, repairs):
        outcome["value"] = body(loop_params)
        return service._ModelTurnOutcome(
            prompt="p", response=ModelResponse(text="done", backend="fake"), should_stop=True,
            retry_after_provider_response=False, provider_response_repairs=repairs, params=loop_params,
        )

    monkeypatch.setattr(service, "_model_turn_or_retry", model_turn)
    monkeypatch.setattr(service, "_renew_exec_lock_if_held", lambda *_a, **_k: None)
    monkeypatch.setattr(service, "_pending_drain_outcome", lambda _agent, _params, rounds: (rounds, None, False, ""))
    monkeypatch.setattr(task_rejected_actions, "sync_task_rejected_actions", lambda *_a, **_k: None)
    service.execute_tool_loop(case.agent, case.params)
    return outcome.get("value")


# 函数用途: 收集运行中 Compact 与 live 摘要两个模块的 INFO 记录（跨线程）。
@contextmanager
def _log_records():
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect(logging.INFO)
    loggers = [logging.getLogger(service.__name__), logging.getLogger(compact_semantic_summary.__name__)]
    saved = [(logger, logger.level, logger.disabled) for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.disabled = False
    try:
        yield records
    finally:
        for logger, level, disabled in saved:
            logger.removeHandler(handler)
            logger.setLevel(level)
            logger.disabled = disabled


# 函数用途: 取出记录里某个结构化字段的全部取值。
def _fields(records: list[logging.LogRecord], key: str) -> list[dict]:
    return [dict(getattr(record, key)) for record in records if isinstance(getattr(record, key, None), dict)]


# 函数用途: 当前登记的本线程预先摘要（基线没有登记表时为 None）。
def _flight(thread_id: str):
    return getattr(service, "_LIVE_COMPACT_FLIGHTS", {}).get(thread_id)


# 函数用途: 预先摘要登记表与循环 owner 表都已清空。
def _registries_empty() -> bool:
    return not getattr(service, "_LIVE_COMPACT_FLIGHTS", {}) and not getattr(service, "_LIVE_COMPACT_FLIGHT_OWNERS", {})


# 函数用途: 模型账里是否已有调用登记了首个可见输出事件（本测试只有摘要调用进账）。
def _first_event_recorded(agent) -> bool:
    return any(record.first_token_at is not None for record in model_call_ledger(agent).records())


# 函数用途: 记录 16 对工具往返并预检：越过预先摘要起点、低于触发线，返回已启动的预先摘要。
def _cross_pressure_point(case: _Case, params: ToolLoopExecuteParams):
    _record_large_write_calls(case.agent, params, start=1, stop=16, chars=1200)
    service.build_tool_loop_prompt(case.agent, params)
    assert case.store.threads.require(case.thread_id).compact_generation == 0
    flight = _flight(case.thread_id)
    assert flight is not None and flight.worker is not None, "no speculative summary started at the pressure point"
    return flight


# 函数用途: 本回合 IR 里涉及给定调用编号的工具调用与结果项。
def _items_for(params: ToolLoopExecuteParams, call_ids: set[str]) -> list[object]:
    return [
        item for item in params.tool_ir_history
        if (isinstance(item, ToolResult) and item.call_id in call_ids)
        or (isinstance(item, AssistantTurn) and any(call.call_id in call_ids for call in item.tool_calls))
    ]


# 函数用途: 本回合 IR 里剩余的工具结果调用编号。
def _remaining_results(params: ToolLoopExecuteParams) -> list[str]:
    return [item.call_id for item in params.tool_ir_history if isinstance(item, ToolResult)]


# 函数用途: 计量结构化字段里不含摘要正文、工具参数或结果正文。
def _assert_no_content(fields: dict) -> None:
    text = repr(fields)
    assert "STATE-" not in text and "checkpoint-" not in text and "compact-live-handoff" not in text


# 函数用途: Stage 1：同步摘要调用记录与 Compact 完成记录都带输入/输出 token、纠正次数与墙钟，且不含内容。
def test_synchronous_live_summary_records_tokens_repairs_and_wall_time(tmp_path, monkeypatch):
    # 第一次分段回复为空，走分段纠正（_SEGMENT_REPAIR_LIMIT_COUNT 路径）。
    case = _case(tmp_path, backend=_Backend(empty_calls=(1,)))

    # 一轮就从起点以下直接越过触发线：没有预先摘要，按原同步路径摘要。
    def body(params):
        _record_large_write_calls(case.agent, params, start=1, stop=18, chars=1200)
        service.build_tool_loop_prompt(case.agent, params)

    with _log_records() as records:
        _run_in_tool_loop(monkeypatch, case, body)

    calls = len(case.agent.backend.calls)
    assert case.store.threads.require(case.thread_id).compact_generation == 1
    call_records = _fields(records, "compact_live_summary_call")
    assert len(call_records) == 1
    call = call_records[0]
    assert call["route"] == "summary_model" and call["outcome"] == "completed"
    assert call["precomputed"] is False and call["summary_kind"] == "semantic"
    assert call["sends"] == calls and call["sends_by_stage"].get("segment_repair") == 1
    assert call["repair_sends"] == 1 and call["transient_retries"] == 0
    assert call["output_tokens"] == sum(70 + number for number in range(1, calls + 1))
    assert call["reported_input_tokens"] == sum(1000 + number for number in range(1, calls + 1))
    assert call["input_tokens"] > 0 and isinstance(call["wall_ms"], int) and call["wall_ms"] >= 0
    _assert_no_content(call)
    completed = _fields(records, "compact_live_summary")
    assert len(completed) == 1
    receipt = completed[0]
    assert receipt["summary_source"] == "synchronous" and receipt["covered_pairs"] is None
    assert receipt["sends"] == calls and receipt["repair_sends"] == 1
    assert receipt["output_tokens"] == call["output_tokens"] and receipt["input_tokens"] == call["input_tokens"]
    assert isinstance(receipt["summary_wall_ms"], int) and receipt["summary_wait_ms"] == 0
    _assert_no_content(receipt)
    assert _registries_empty()


# 函数用途: 起点处启动的预先摘要在触发线被采用：不发第二次摘要请求，起点之后的工具往返原样保留。
def test_precomputed_summary_applied_at_trigger_keeps_post_snapshot_pairs(tmp_path, monkeypatch):
    case = _case(tmp_path)
    backend = case.agent.backend
    seen: dict[str, object] = {}

    def body(params):
        flight = _cross_pressure_point(case, params)
        assert flight.worker.join(_WAIT_S)
        seen["speculative_calls"] = len(backend.calls)
        _record_large_write_calls(case.agent, params, start=17, stop=17, chars=1200)
        service.build_tool_loop_prompt(case.agent, params)
        # 同一周期同一线程至多一份预先摘要。
        assert _flight(case.thread_id) is flight and len(backend.calls) == seen["speculative_calls"]
        _record_large_write_calls(case.agent, params, start=18, stop=18, chars=1200)
        seen["tail"] = _items_for(params, {"write_17", "write_18"})
        service.build_tool_loop_prompt(case.agent, params)
        seen["remaining"] = _remaining_results(params)
        seen["history"] = list(params.tool_ir_history)

    with _log_records() as records:
        _run_in_tool_loop(monkeypatch, case, body)

    assert seen["speculative_calls"] > 0
    assert len(backend.calls) == seen["speculative_calls"], "trigger issued a second summary request"
    assert all(ident != threading.get_ident() for ident in backend.calls)
    assert case.store.threads.require(case.thread_id).compact_generation == 1
    assert seen["remaining"] == ["write_17", "write_18"]
    assert len(seen["tail"]) == 4
    assert all(any(item is kept for kept in seen["history"]) for item in seen["tail"])
    receipt = _fields(records, "compact_live_summary")[-1]
    assert receipt["summary_source"] == "precomputed" and receipt["covered_pairs"] == 16
    assert receipt["sends"] == seen["speculative_calls"]
    assert [row["precomputed"] for row in _fields(records, "compact_live_summary_call")] == [True]
    events = [(row["event"], row["reason"]) for row in _fields(records, "compact_live_precompute")]
    assert events == [("started", ""), ("consumed", "consumed")]
    assert _registries_empty()


# LLM: 每种不一致都在触发线前制造：另一请求先提交同线程 Compact（代次）、覆盖范围内的工具对被摘除（来源）、
#   换模型后端、换摘要范围、回合改绑到另一会话线程。触发线处丢弃候选，原同步路径完整摘要并提交，熔断保持关闭。
# 函数用途: 任一绑定不一致都丢弃预先摘要并照原同步路径执行。
@pytest.mark.parametrize("change", ["generation", "source", "model", "scope", "thread"])
def test_binding_mismatch_discards_candidate_and_runs_synchronous_path(tmp_path, monkeypatch, change):
    case = _case(tmp_path, with_context=change not in {"generation", "thread"})
    first_backend = case.agent.backend
    seen: dict[str, object] = {}

    def body(params):
        flight = _cross_pressure_point(case, params)
        assert flight.worker.join(_WAIT_S)
        seen["speculative_calls"] = len(first_backend.calls)
        stop = 18
        if change == "generation":
            other = _run_params(case.agent, case.store, case.thread_id, request_id="r2", with_context=False)
            _record_large_write_calls(case.agent, other, start=101, stop=120, chars=1200)
            service.build_tool_loop_prompt(case.agent, other)
            assert case.store.threads.require(case.thread_id).compact_generation == 1
        elif change == "source":
            assert drop_tool_call_pairs(params, {"write_3"}, drop_completed_tool_turns=True) == 1
            stop = 19
        elif change == "model":
            case.agent.backend = _Backend()
        elif change == "scope":
            scope = CompactScope(kind="turn", turn_id="turn-precompute")
            object.__setattr__(params, "compact_context", AppliedCompactContext(
                thread_id=case.thread_id, scope=scope,
                view=resolve_compact_summary_view(case.agent, case.store.threads.require(case.thread_id), scope),
            ))
        else:
            seen["thread"] = _thread(case.store, "rebound").thread_id
            params.task_attributes["conversation_thread_id"] = seen["thread"]
        seen["calls_before_trigger"] = len(case.agent.backend.calls)
        _record_large_write_calls(case.agent, params, start=17, stop=stop, chars=1200)
        service.build_tool_loop_prompt(case.agent, params)
        seen["calls_after_trigger"] = len(case.agent.backend.calls)

    with _log_records() as records:
        _run_in_tool_loop(monkeypatch, case, body)

    assert seen["calls_after_trigger"] > seen["calls_before_trigger"], "synchronous summary did not run"
    receipt = _fields(records, "compact_live_summary")[-1]
    assert receipt["summary_source"] == "synchronous" and receipt["covered_pairs"] is None
    discarded = [row["reason"] for row in _fields(records, "compact_live_precompute") if row["event"] == "discarded"]
    assert "consumed" not in [row["event"] for row in _fields(records, "compact_live_precompute")]
    compacted_thread = seen.get("thread", case.thread_id)
    expected_generation = 2 if change == "generation" else 1
    assert case.store.threads.require(compacted_thread).compact_generation == expected_generation
    assert case.store.threads.require(compacted_thread).compact_consecutive_failures == 0
    if change == "thread":
        # 原线程的候选不能用于改绑后的线程；它在回合结束时被取消。
        assert case.store.threads.require(case.thread_id).compact_generation == 0
        assert discarded == ["turn_end"]
    else:
        assert discarded == [{"source": "source", "model": "model", "scope": "scope"}.get(change, "generation")]
    assert _registries_empty()


# 函数用途: 预先摘要失败或为空只丢弃候选：不记熔断、不发失败进度，触发线照原同步路径成功提交。
@pytest.mark.parametrize("mode", ["raise", "empty"])
def test_speculative_failure_leaves_compact_circuit_closed(tmp_path, monkeypatch, mode):
    case = _case(tmp_path, backend=_Backend(mode=mode))
    backend = case.agent.backend
    seen: dict[str, object] = {}

    def body(params):
        flight = _cross_pressure_point(case, params)
        assert flight.worker.join(_WAIT_S)
        assert not flight.raw_summary
        thread = case.store.threads.require(case.thread_id)
        seen["failures_after_speculative"] = thread.compact_consecutive_failures
        backend.mode = "ok"
        _record_large_write_calls(case.agent, params, start=17, stop=18, chars=1200)
        service.build_tool_loop_prompt(case.agent, params)

    with _log_records() as records:
        _run_in_tool_loop(monkeypatch, case, body)

    thread = case.store.threads.require(case.thread_id)
    assert seen["failures_after_speculative"] == 0
    assert thread.compact_consecutive_failures == 0 and thread.compact_generation == 1
    assert not [row for row in case.params.effective_on_chunk.progress_rows if row.get("phase") == "failed"]
    speculative = [row for row in _fields(records, "compact_live_summary_call") if row["precomputed"]]
    assert [(row["outcome"], bool(row["error_code"])) for row in speculative] == [("failed", True)]
    events = [(row["event"], row["reason"]) for row in _fields(records, "compact_live_precompute")]
    assert events == [("started", ""), ("discarded", speculative[0]["error_code"])]
    assert _fields(records, "compact_live_summary")[-1]["summary_source"] == "synchronous"
    assert _registries_empty()


# LLM: /stop 在主模型请求里表现为中断异常穿出循环；正常收口则是回合结束。两者都经循环 finally 取消仍在运行的
#   预先摘要：后台请求被中断、工作项结算、登记表清空，不计 Compact 失败。
# 函数用途: 停止或回合结束时取消运行中的预先摘要，不留下运行中的后台调用。
@pytest.mark.parametrize("ending", ["stop", "turn_end"])
def test_stop_or_turn_end_cancels_running_speculative_call(tmp_path, monkeypatch, ending):
    case = _case(tmp_path, backend=_Backend(mode="block"))
    backend = case.agent.backend
    seen: dict[str, object] = {}

    def body(params):
        seen["flight"] = _cross_pressure_point(case, params)
        assert backend.entered.wait(_WAIT_S)
        if ending == "stop":
            raise InterruptedError("stop requested")

    with _log_records() as records:
        if ending == "stop":
            with pytest.raises(InterruptedError, match="stop requested"):
                _run_in_tool_loop(monkeypatch, case, body)
        else:
            _run_in_tool_loop(monkeypatch, case, body)
        flight = seen["flight"]
        assert flight.worker.join(_WAIT_S), "speculative call kept running after the turn ended"

    assert backend.interrupted.is_set() and not flight.worker.is_alive()
    assert _registries_empty()
    thread = case.store.threads.require(case.thread_id)
    assert thread.compact_consecutive_failures == 0 and thread.compact_generation == 0
    events = [(row["event"], row["reason"]) for row in _fields(records, "compact_live_precompute")]
    assert events == [("started", ""), ("discarded", "turn_end")]
    assert [row["outcome"] for row in _fields(records, "compact_live_summary_call")] == ["interrupted"]


# LLM: 触发线处绑定成立，前台等待仍在运行的预先摘要；/stop 中断前台线程时取消后台请求，按原合同以中断上抛，
#   只发 superseded 进度，不记失败。等待开始的信号取自等待前归还 SQLite 闲置连接这一步（只旁听，原函数照常执行）。
# 函数用途: 前台在触发线等待预先摘要时被停止，后台请求一并取消。
def test_stop_while_waiting_at_trigger_cancels_speculative_call(tmp_path, monkeypatch):
    case = _case(tmp_path, backend=_Backend(mode="block"))
    backend = case.agent.backend
    seen: dict[str, object] = {}
    waiting = threading.Event()
    release_idle = sqlite_scope.release_idle_scope_connections

    def release_then_signal() -> None:
        release_idle()
        waiting.set()

    monkeypatch.setattr(sqlite_scope, "release_idle_scope_connections", release_then_signal)

    def body(params):
        seen["flight"] = _cross_pressure_point(case, params)
        assert backend.entered.wait(_WAIT_S)
        foreground = threading.get_ident()

        # 等前台进入等待后中断前台线程；等不到也中断，避免实现缺陷时挂死（随后的断言会失败）。
        def stop_foreground() -> None:
            waiting.wait(_WAIT_S)
            set_interrupt(True, foreground)

        seen["stopper"] = threading.Thread(target=stop_foreground, daemon=True)
        seen["stopper"].start()
        _record_large_write_calls(case.agent, params, start=17, stop=18, chars=1200)
        service.build_tool_loop_prompt(case.agent, params)

    try:
        with _log_records() as records:
            with pytest.raises(InterruptedError):
                _run_in_tool_loop(monkeypatch, case, body)
            flight = seen["flight"]
            assert flight.worker.join(_WAIT_S), "speculative call kept running after the stop"
    finally:
        set_interrupt(False)
    seen["stopper"].join(_WAIT_S)
    assert not seen["stopper"].is_alive() and waiting.is_set()
    assert backend.interrupted.is_set() and not flight.worker.is_alive()
    assert _registries_empty()
    thread = case.store.threads.require(case.thread_id)
    assert thread.compact_consecutive_failures == 0 and thread.compact_generation == 0
    phases = [row.get("phase") for row in case.params.effective_on_chunk.progress_rows]
    assert "superseded" in phases and "failed" not in phases
    events = [(row["event"], row["reason"]) for row in _fields(records, "compact_live_precompute")]
    assert events == [("started", ""), ("discarded", "interrupted")]
    assert [row["outcome"] for row in _fields(records, "compact_live_summary_call")] == ["interrupted"]


# LLM: 触发线处预先摘要仍在运行：绑定成立时前台等它结束并采用（不发第二次摘要请求）；绑定已不成立（换了模型后端）
#   时不等待，立即取消后台请求并照原同步路径摘要。前台开始等待的信号同上一用例（只旁听，原函数照常执行）。
# 函数用途: 前台只在绑定成立时等待仍在运行的预先摘要。
@pytest.mark.parametrize("binding", ["valid", "mismatch"])
def test_trigger_waits_for_running_speculative_call_only_when_binding_holds(tmp_path, monkeypatch, binding):
    held = _Backend(mode="hold" if binding == "valid" else "block")
    case = _case(tmp_path, backend=held)
    seen: dict[str, object] = {}
    waiting = threading.Event()
    release_idle = sqlite_scope.release_idle_scope_connections

    def release_then_signal() -> None:
        release_idle()
        waiting.set()
        held.release.set()

    monkeypatch.setattr(sqlite_scope, "release_idle_scope_connections", release_then_signal)

    def body(params):
        seen["flight"] = _cross_pressure_point(case, params)
        assert held.entered.wait(_WAIT_S)
        if binding == "mismatch":
            case.agent.backend = _Backend()
        _record_large_write_calls(case.agent, params, start=17, stop=18, chars=1200)
        service.build_tool_loop_prompt(case.agent, params)
        seen["remaining"] = _remaining_results(params)

    with _log_records() as records:
        _run_in_tool_loop(monkeypatch, case, body)
        assert seen["flight"].worker.join(_WAIT_S)

    thread = case.store.threads.require(case.thread_id)
    assert thread.compact_generation == 1 and thread.compact_consecutive_failures == 0
    events = [(row["event"], row["reason"]) for row in _fields(records, "compact_live_precompute")]
    receipt = _fields(records, "compact_live_summary")[-1]
    if binding == "valid":
        assert seen["remaining"] == ["write_17", "write_18"]
        assert waiting.is_set(), "foreground did not wait for the running speculative call"
        assert all(ident != threading.get_ident() for ident in held.calls), "trigger issued a second summary request"
        assert events == [("started", ""), ("consumed", "consumed")]
        assert receipt["summary_source"] == "precomputed" and receipt["summary_wait_ms"] >= 0
    else:
        assert not waiting.is_set(), "foreground waited although the binding no longer matched"
        assert held.interrupted.is_set() and len(case.agent.backend.calls) > 0
        assert events == [("started", ""), ("discarded", "model")]
        assert receipt["summary_source"] == "synchronous"
    assert _registries_empty()


# 函数用途: 只回收覆盖范围仍降不到触发线以下时丢弃预先摘要，照原同步路径完整摘要后提交。
def test_candidate_at_or_above_trigger_falls_back_to_synchronous_path(tmp_path, monkeypatch):
    case = _case(tmp_path)
    backend = case.agent.backend
    seen: dict[str, object] = {}

    def body(params):
        flight = _cross_pressure_point(case, params)
        assert flight.worker.join(_WAIT_S)
        seen["speculative_calls"] = len(backend.calls)
        # 起点之后长出的两对很大：只摘除覆盖范围内的工具对无法降到触发线以下。
        _record_large_write_calls(case.agent, params, start=17, stop=18, chars=24_000)
        service.build_tool_loop_prompt(case.agent, params)

    with _log_records() as records:
        _run_in_tool_loop(monkeypatch, case, body)

    assert len(backend.calls) > seen["speculative_calls"], "synchronous summary did not run after the fallback"
    thread = case.store.threads.require(case.thread_id)
    assert thread.compact_generation == 1 and thread.compact_consecutive_failures == 0
    events = [(row["event"], row["reason"]) for row in _fields(records, "compact_live_precompute")]
    assert events == [("started", ""), ("consumed", "consumed"), ("discarded", "above_trigger")]
    assert [row["summary_source"] for row in _fields(records, "compact_live_summary")] == ["synchronous"]
    phases = [row.get("phase") for row in case.params.effective_on_chunk.progress_rows]
    assert "superseded" in phases and phases[-1] == "completed" and "failed" not in phases
    assert _registries_empty()


# LLM: 越过起点后用户插话（运行中 steer）追加进 IR，随后长到触发线。候选摘要没看到这条插话；若被采用，摘要排在
#   插话之后，会把插话之前的计划当成最新状态。触发线必须放弃候选（source），由看到插话的同步摘要提交。
# 函数用途: 起点之后的用户插话让预先摘要作废，安装的摘要一定来自看到这条插话的请求。
def test_user_steer_after_pressure_point_discards_candidate(tmp_path, monkeypatch):
    marker = "STEER-PRECOMPUTE"
    backend = _Backend(marker=marker)
    case = _case(tmp_path, backend=backend)
    seen: dict[str, object] = {}

    def body(params):
        flight = _cross_pressure_point(case, params)
        assert flight.worker.join(_WAIT_S)
        seen["speculative_calls"] = len(backend.calls)
        params.tool_ir_history.append(UserTurn(f"{marker}: stop writing checkpoints; switch to plan B",
                                               input_ids=("steer-1",)))
        _record_large_write_calls(case.agent, params, start=17, stop=18, chars=1200)
        service.build_tool_loop_prompt(case.agent, params)
        seen["history"] = list(params.tool_ir_history)

    with _log_records() as records:
        _run_in_tool_loop(monkeypatch, case, body)

    speculative = seen["speculative_calls"]
    assert speculative > 0 and not any(backend.saw_marker[:speculative])
    history = seen["history"]
    steer = next(index for index, item in enumerate(history) if isinstance(item, UserTurn) and marker in item.text)
    summaries = [(index, item) for index, item in enumerate(history) if isinstance(item, CompactionSummary)]
    assert len(summaries) == 1 and summaries[0][0] > steer
    label = re.search(r"摘要-(\d+)", summaries[0][1].text)
    assert label is not None
    assert backend.saw_marker[int(label.group(1)) - 1], "the installed summary never saw the user steer"
    events = [(row["event"], row["reason"]) for row in _fields(records, "compact_live_precompute")]
    assert events == [("started", ""), ("discarded", "source")]
    assert _fields(records, "compact_live_summary")[-1]["summary_source"] == "synchronous"
    thread = case.store.threads.require(case.thread_id)
    assert thread.compact_generation == 1 and thread.compact_consecutive_failures == 0
    assert _registries_empty()


# LLM: 回归护栏（不是证伪用例，在评审快照上同样通过）。推理模型的摘要请求先输出思考片段，思考片段走
#   on_thinking_delta，辅助调用只接 on_chunk，所以出现可见正文前模型账没有首个事件；非流式后端同样如此。
#   触发线处这样仍在运行、绑定成立的预先摘要必须照常等待并采用，全程只有这一次摘要调用，不能因为还没有可见输出
#   就放弃它再重做同步摘要。hold 的首个请求在测试放行前没有任何可见输出；前台开始等待的信号同上面的等待用例。
# 函数用途: 触发线等待尚无可见输出的预先摘要并采用它，不另发同步摘要。
def test_trigger_waits_for_speculative_call_without_visible_output(tmp_path, monkeypatch):
    backend = _Backend(mode="hold")
    case = _case(tmp_path, backend=backend)
    seen: dict[str, object] = {}
    waiting = threading.Event()
    release_idle = sqlite_scope.release_idle_scope_connections

    def release_then_signal() -> None:
        release_idle()
        waiting.set()
        backend.release.set()

    monkeypatch.setattr(sqlite_scope, "release_idle_scope_connections", release_then_signal)

    def body(params):
        seen["flight"] = _cross_pressure_point(case, params)
        assert backend.entered.wait(_WAIT_S)
        seen["first_event"] = _first_event_recorded(case.agent)
        _record_large_write_calls(case.agent, params, start=17, stop=18, chars=1200)
        service.build_tool_loop_prompt(case.agent, params)
        seen["remaining"] = _remaining_results(params)

    with _log_records() as records:
        _run_in_tool_loop(monkeypatch, case, body)
        assert seen["flight"].worker.join(_WAIT_S)

    assert seen["first_event"] is False, "the held speculative call already had visible output"
    assert waiting.is_set(), "foreground did not wait for the speculative call without visible output"
    events = [(row["event"], row["reason"]) for row in _fields(records, "compact_live_precompute")]
    assert events == [("started", ""), ("consumed", "consumed")]
    assert [row["precomputed"] for row in _fields(records, "compact_live_summary_call")] == [True]
    assert all(ident != threading.get_ident() for ident in backend.calls), "trigger issued a second summary request"
    receipt = _fields(records, "compact_live_summary")[-1]
    assert receipt["summary_source"] == "precomputed" and seen["remaining"] == ["write_17", "write_18"]
    thread = case.store.threads.require(case.thread_id)
    assert thread.compact_generation == 1 and thread.compact_consecutive_failures == 0
    assert _registries_empty()
