"""模型自动重连行与上下文压缩进度条的 TUI 动画合同（合成数据）。"""

from __future__ import annotations

import threading

from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message
from agent_py_agent.cli.chat_parts import tui_threading
from agent_py_agent.cli.chat_parts.tui_block_renderer import (
    COMPACT_SPINNER_GLYPHS,
    MODEL_RETRY_GLYPHS,
    TuiBlockRenderCache,
    TuiRenderContext,
    render_tui_snapshot,
    tui_render_context_key,
)
from agent_py_agent.cli.chat_parts.tui_events import TuiEventSequencer
from agent_py_agent.cli.chat_parts.tui_markdown import fragments_text
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime, TuiTurnSummary
from agent_py_agent.cli.chat_parts.tui_view_model import TuiStateStore


def _retry_event(attempt: int, total: int, wait: float, *, status: int | None = None, final: bool = False,
                 error_code: str = "") -> dict:
    retry: dict = {"scope": "model_turn", "attempt": attempt, "total": total, "wait_seconds": wait}
    if status is not None:
        retry["http_status"] = status
    if final:
        retry["final"] = True
    if error_code:
        retry["error_code"] = error_code
    return {"kind": "runtime_progress", "verbose_level": "normal",
            "text": f"模型服务暂时不可用，{wait:g} 秒后自动重连（连接 {attempt}/{total}）", "retry": retry}


def _retry_rows(runtime: TuiRuntime) -> list:
    return [block for block in runtime.store.snapshot().active_blocks if block.role == "model_retry"]


def _line_with(frame, needle: str):
    return next(line for line in frame.transcript_lines if needle in fragments_text(line))


def _started_turn(name: str) -> tuple[TuiRuntime, object]:
    runtime = TuiRuntime(f"session-{name}")
    runtime.enqueue_prompt(f"request-{name}", "continue", queued=False)
    return runtime, runtime.begin_turn(f"request-{name}")


def test_retry_row_animates_counts_down_and_stays_one_row() -> None:
    runtime, turn = _started_turn("countdown")
    assert turn.on_gateway_event(_retry_event(1, 3, 5.0, status=503))
    assert turn.on_gateway_event(_retry_event(2, 3, 8.0, status=503))

    rows = _retry_rows(runtime)
    assert len(rows) == 1, "每次重连替换同一条动画行，不叠加"
    retry_at = rows[0].metadata["retry_at"]
    snapshot = runtime.store.snapshot()

    def line(now: float, tick: int = 0) -> tuple:
        return _line_with(render_tui_snapshot(snapshot, TuiRenderContext(width=100, spinner_index=tick, now=now)),
                          "正在重连")

    waiting = line(retry_at - 7.6)
    assert fragments_text(waiting) == (
        f"{MODEL_RETRY_GLYPHS[0]} 模型服务暂时不可用，正在重连 · 第 2/3 次 · 8 秒后重试 · HTTP 503"
    )
    assert "3 秒后重试" in fragments_text(line(retry_at - 3.2))
    assert "1 秒后重试" in fragments_text(line(retry_at - 0.4))
    due = fragments_text(line(retry_at + 0.5))
    assert "正在重连…" in due and "秒后重试" not in due
    # 动画逐帧换字形，其余文字不动；整帧缓存键也随帧变化，不会把动画冻在第一帧。
    assert [fragments_text(line(retry_at - 7.6, tick))[0] for tick in range(8)] == list(MODEL_RETRY_GLYPHS)
    keys = {tui_render_context_key(snapshot, TuiRenderContext(width=100, spinner_index=tick, now=retry_at - 5))
            for tick in range(3)}
    assert len(keys) == 3
    cache = TuiBlockRenderCache()
    cached = [_line_with(render_tui_snapshot(snapshot, TuiRenderContext(width=100, spinner_index=tick,
                                                                        now=retry_at - 5 + tick), cache=cache),
                         "正在重连") for tick in range(2)]
    assert fragments_text(cached[0]) != fragments_text(cached[1])
    assert not any(block.kind == "system_message" for block in snapshot.stable_blocks)


def test_retry_row_settles_when_model_output_resumes() -> None:
    runtime, turn = _started_turn("resume")
    assert turn.on_gateway_event(_retry_event(1, 3, 2.0))
    assert len(_retry_rows(runtime)) == 1

    assert turn.on_gateway_event({"kind": "model_delta", "text": "接着回答。"})

    assert _retry_rows(runtime) == []
    assert not any("重连" in block.text for block in runtime.store.snapshot().stable_blocks)


def test_final_retry_and_turn_end_leave_no_row() -> None:
    code = "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED"
    runtime, turn = _started_turn("final")
    assert turn.on_gateway_event(_retry_event(1, 2, 2.0))
    assert turn.on_gateway_event(_retry_event(2, 2, 0.0, final=True, error_code=code))

    assert _retry_rows(runtime) == []
    lines = [block for block in runtime.store.snapshot().stable_blocks if block.kind == "system_message"]
    assert [(block.role, block.text) for block in lines] == [("system", gateway_client_error_message(code))]

    runtime, turn = _started_turn("ended")
    assert turn.on_gateway_event(_retry_event(1, 3, 30.0))
    assert len(_retry_rows(runtime)) == 1
    runtime.complete_turn("request-ended", TuiTurnSummary(ok=False, error="模型暂时不可用"))
    assert _retry_rows(runtime) == []


def _compact_store(clock: float, payload: dict) -> TuiStateStore:
    store = TuiStateStore()
    seq = TuiEventSequencer("compact-anim", clock=lambda: clock)
    store.publish(seq.emit("turn_started", "started", "turn"))
    store.publish(seq.emit("conversation_compaction_started", "started", "compact:req:1",
                           {"generation": 1, "source_kind": "conversation_transcript", **payload}))
    return store


def _meter_cells(line: tuple) -> list[tuple[str, str]]:
    cells: list[tuple[str, str]] = []
    for fragment in line:
        style, text = fragment[0], fragment[1]
        if text and set(text) <= {"━", "─"}:
            cells.extend((style, char) for char in text)
    return cells


def test_compaction_ring_shimmer_and_elapsed_time() -> None:
    store = _compact_store(100.0, {"percent": 50, "stage": "summarizing"})
    snapshot = store.snapshot()

    def line(tick: int, now: float = 112.4) -> tuple:
        frame = render_tui_snapshot(snapshot, TuiRenderContext(width=100, spinner_index=tick, now=now))
        return _line_with(frame, "正在压缩")

    # 旋转环：8 帧一圈，逐帧前进。
    assert [fragments_text(line(tick))[0] for tick in range(8)] == list(COMPACT_SPINNER_GLYPHS)
    text = fragments_text(line(0))
    assert "[" not in text and "50% · 正在生成摘要 · 0:12" in text
    assert fragments_text(line(0, now=175.0)).endswith("· 1:15")

    def bright(tick: int) -> list[int]:
        return [index for index, (style, _) in enumerate(_meter_cells(line(tick))) if style == "class:tui-strong"]

    cells = _meter_cells(line(0))
    assert len(cells) == 24
    assert [char for _, char in cells] == ["━"] * 12 + ["─"] * 12
    assert {style for style, _ in cells[12:]} == {"class:tui-muted"}
    # 亮光只在已完成的 12 格上从左往右扫，扫完停几帧。
    assert bright(3) == [1, 2]
    assert bright(8) == [6, 7]
    assert bright(13) == [11]
    assert bright(16) == []
    assert {style for style, _ in _meter_cells(line(16))[:12]} == {"class:tui-spinner-highlight"}


def test_indeterminate_compaction_pulse_moves_over_muted_track() -> None:
    store = _compact_store(100.0, {"percent": 0, "stage": "preparing", "indeterminate": True})
    snapshot = store.snapshot()

    def lit(tick: int) -> list[int]:
        frame = render_tui_snapshot(snapshot, TuiRenderContext(width=100, spinner_index=tick, now=101.0))
        cells = _meter_cells(_line_with(frame, "正在压缩"))
        assert len(cells) == 24
        assert all(char == ("━" if style == "class:tui-spinner-highlight" else "─") for style, char in cells)
        return [index for index, (style, _) in enumerate(cells) if style == "class:tui-spinner-highlight"]

    assert lit(0) == [0, 1, 2, 3, 4]
    assert lit(7) == [7, 8, 9, 10, 11]
    assert lit(25) == [13, 14, 15, 16, 17]
    frame = render_tui_snapshot(snapshot, TuiRenderContext(width=100, spinner_index=0, now=101.0))
    assert "%" not in fragments_text(_line_with(frame, "正在压缩"))


def test_refresh_keeps_full_rate_while_retry_or_compaction_row_is_shown(monkeypatch) -> None:
    now = [100.0]
    monkeypatch.setattr(tui_threading.time, "monotonic", lambda: now[0])
    base = tui_threading.TUI_REFRESH_INTERVAL_SECONDS
    runtime, turn = _started_turn("cadence")
    stop = threading.Event()
    cadence = tui_threading._RefreshCadence(stop)
    try:
        assert turn.on_gateway_event(_retry_event(1, 3, 30.0))
        assert runtime.needs_periodic_refresh()
        assert cadence.delay(runtime) == base
        now[0] += 12.0
        assert cadence.delay(runtime) == base, "重连动画行在场时不退避"

        assert turn.on_gateway_event({"kind": "model_delta", "text": "好了。"})
        assert cadence.delay(runtime) == base
        now[0] += 12.0
        assert cadence.delay(runtime) == 1.0, "动画行收起后照常退避"

        seq = TuiEventSequencer("cadence-compact", clock=lambda: now[0])
        runtime.store.publish(seq.emit("conversation_compaction_started", "started", "compact:req:cadence",
                                       {"generation": 1, "percent": 5, "stage": "preparing"}))
        assert cadence.delay(runtime) == base
        now[0] += 12.0
        assert cadence.delay(runtime) == base, "压缩进度条在场时不退避"
    finally:
        stop.set()
        cadence.signals.close()
