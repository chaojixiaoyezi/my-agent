"""T2-1: streaming tokens while refresh thread is awake avoid extra wakes without losing final frames."""
from __future__ import annotations

import threading
from types import SimpleNamespace

from agent_py_agent.cli.chat_parts import tui_threading
from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext, render_tui_snapshot
from agent_py_agent.cli.chat_parts.tui_events import TuiEventSequencer
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime, TuiTurnSummary
from agent_py_agent.cli.chat_parts.tui_view import TuiFrameProvider


def _render_text(runtime: TuiRuntime) -> str:
    ctx = TuiRenderContext(
        width=120,
        agent_name="my-agent",
        model_name="synthetic-model",
        workspace="/tmp/synthetic",
        now=1700000010.0,
    )
    frame = render_tui_snapshot(runtime.store.snapshot(), ctx)
    return "\n".join("".join(seg[1] for seg in line) for line in frame.transcript_lines)


def test_streaming_100_tokens_final_frame_matches_and_never_leaves_token_undrawn(monkeypatch):
    monkeypatch.setattr("agent_py_agent.cli.chat_parts.tui_runtime.time.time", lambda: 1700000005.0)
    monkeypatch.setattr("agent_py_agent.cli.chat_parts.tui_runtime.time.monotonic", lambda: 100.0)
    # Reference runtime rendered directly without refresh-loop involvement.
    ref = TuiRuntime("t2-1-ref")
    ref.enqueue_prompt("req-1", "count tokens", queued=False)
    ref_turn = ref.begin_turn("req-1")
    full_reply = "".join(f" tok{i}" for i in range(100))
    for i in range(100):
        ref_turn.write_model(f" tok{i}", public_stream=True)
    ref.complete_turn("req-1", TuiTurnSummary(response_text=full_reply))
    expected_text = _render_text(ref)
    assert "tok99" in "".join(line.strip() for line in expected_text.splitlines())

    # Live runtime wired identically to tui_ui_setup (TuiFrameProvider -> app.invalidate + _refresh_loop).
    runtime = TuiRuntime("t2-1-live")
    runtime.enqueue_prompt("req-1", "count tokens", queued=False)
    turn = runtime.begin_turn("req-1")

    drawn_snapshots: list[str] = []
    waits: list[float | None] = []
    provider = TuiFrameProvider(
        runtime.store,
        lambda width: TuiRenderContext(
            width=width,
            agent_name="my-agent",
            model_name="synthetic-model",
            workspace="/tmp/synthetic",
            now=1700000010.0,
        ),
    )

    def _invalidate() -> None:
        frame = provider.frame(120)
        drawn_snapshots.append(
            "\n".join("".join(seg[1] for seg in line) for line in frame.transcript_lines)
        )

    app = SimpleNamespace(invalidate=_invalidate)
    provider.set_invalidate_callback(app.invalidate)

    def fake_wait(signals, delay):
        waits.append(delay)
        if len(waits) == 1:
            # Awake on fast tick: stream 100 tokens and finish before this tick ends.
            for i in range(100):
                turn.write_model(f" tok{i}", public_stream=True)
            runtime.complete_turn("req-1", TuiTurnSummary(response_text=full_reply))
            signals.was_woken = signals.event.is_set()
            signals.event.clear()
            return False
        signals.was_woken = False
        # Stop once parked after streaming finishes.
        return delay is None or len(waits) >= 6

    monkeypatch.setattr(tui_threading._WakeableStop, "wait", fake_wait)
    tui_threading._refresh_loop(None, [app], runtime)

    assert drawn_snapshots, "no frame drawn for streamed/terminal turn"
    assert drawn_snapshots[-1] == expected_text
    joined = "".join(line.strip() for line in drawn_snapshots[-1].splitlines())
    assert "tok0" in joined and "tok99" in joined


def test_parked_refresh_thread_wakes_on_single_token_and_draws_final_frame(monkeypatch):
    runtime = TuiRuntime("t2-1-parked")
    waits: list[float | None] = []
    drawn: list[str] = []
    app = SimpleNamespace(invalidate=lambda: drawn.append(_render_text(runtime)))

    def fake_wait(signals, delay):
        waits.append(delay)
        if delay is None and len(waits) == 2:
            # Refresh thread is parked: publish a single background response token.
            assert not signals.event.is_set()
            runtime.publish_background_response("woke-token-final", thread_id="thr-p", message_id="m-p")
            assert signals.event.is_set(), "single token while parked must wake refresh thread"
            signals.event.clear()
            signals.was_woken = True
            return False
        signals.was_woken = False
        return len(waits) >= 5

    monkeypatch.setattr(tui_threading._WakeableStop, "wait", fake_wait)
    tui_threading._refresh_loop(None, [app], runtime)

    assert None in waits
    assert drawn, "parked wake did not draw final frame"
    assert "woke-token-final" in drawn[-1]


def test_quiet_two_seconds_wakes_on_single_token(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(tui_threading.time, "monotonic", lambda: now[0])

    runtime = TuiRuntime("t2-1-quiet")
    seq = TuiEventSequencer("t2-1-quiet", clock=lambda: now[0])
    stop = threading.Event()
    cadence = tui_threading._RefreshCadence(stop)
    try:
        # Initial fast tick binds store.
        assert cadence.delay(runtime) == tui_threading.TUI_REFRESH_INTERVAL_SECONDS
        cadence.signals.event.clear()

        # Advance clock by >= 2.0s without calling delay() yet: quiet >= 2s must wake on 1 token.
        now[0] += 2.0
        runtime.store.publish(seq.emit("assistant_text", "started", "a-q1", {"text": "wake-after-2s"}))
        assert cadence.signals.event.is_set(), "single token after >=2s quiet must wake refresh thread"
        cadence.signals.event.clear()

        # Bind the new snapshot at fast tick, then let 3s elapse to enter slow tick (0.5s).
        assert cadence.delay(runtime) == tui_threading.TUI_REFRESH_INTERVAL_SECONDS
        now[0] += 3.0
        assert cadence.delay(runtime) == 0.5
        cadence.signals.event.clear()
        now[0] += 0.1
        runtime.store.publish(seq.emit("assistant_text", "updated", "a-q1", {"text": " wake-slow"}))
        assert cadence.signals.event.is_set(), "single token during backed-off slow tick must wake refresh thread"
    finally:
        stop.set()
        cadence.signals.close()


def test_park_recheck_race_does_not_swallow_terminal_frame(monkeypatch):
    """If a terminal event arrives right between needs_periodic_refresh() and parking, it must still draw."""
    runtime = TuiRuntime("t2-1-race")
    drawn: list[str] = []
    waits: list[float | None] = []
    app = SimpleNamespace(invalidate=lambda: drawn.append(_render_text(runtime)))

    orig_needs = runtime.needs_periodic_refresh
    calls = {"n": 0}

    def racy_needs_periodic_refresh() -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            # First check returns False, then a terminal message arrives right before parking.
            res = orig_needs()
            assert res is False
            runtime.publish_background_response("race-final-token", thread_id="thr-r", message_id="m-r")
            return False
        return orig_needs()

    monkeypatch.setattr(runtime, "needs_periodic_refresh", racy_needs_periodic_refresh)

    def fake_wait(signals, delay):
        waits.append(delay)
        if signals.event.is_set():
            signals.event.clear()
            signals.was_woken = True
            return False
        signals.was_woken = False
        return delay is None or len(waits) >= 6

    monkeypatch.setattr(tui_threading._WakeableStop, "wait", fake_wait)
    tui_threading._refresh_loop(None, [app], runtime)

    assert drawn, "terminal frame arriving during park transition was swallowed without invalidate()"
    assert "race-final-token" in drawn[-1]

    # Also cover the window where snapshot was unchanged at re-check time (changed=False)
    # and _terminal_refresh_pending becomes True right before the park-guard check.
    runtime2 = TuiRuntime("t2-1-race2")
    drawn2: list[int] = []
    waits2: list[float | None] = []
    app2 = SimpleNamespace(invalidate=lambda: drawn2.append(len(waits2)))
    orig_needs2 = runtime2.needs_periodic_refresh
    calls2 = {"n": 0}

    def late_pending_needs() -> bool:
        calls2["n"] += 1
        if calls2["n"] == 2:
            # Simulates _terminal_refresh_pending arriving right after snapshot check with changed=False.
            with runtime2._lock:
                runtime2._terminal_refresh_pending = True
        return orig_needs2()

    monkeypatch.setattr(runtime2, "needs_periodic_refresh", late_pending_needs)

    def fake_wait2(signals, delay):
        waits2.append(delay)
        signals.was_woken = False
        return delay is None or len(waits2) >= 6

    monkeypatch.setattr(tui_threading._WakeableStop, "wait", fake_wait2)
    tui_threading._refresh_loop(None, [app2], runtime2)
    if calls2["n"] >= 2:
        assert drawn2, "terminal refresh pending during park re-check was consumed without invalidate()"


def test_regression_100_streamed_tokens_while_awake_cause_zero_extra_wakeups(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(tui_threading.time, "monotonic", lambda: now[0])

    runtime = TuiRuntime("t2-1-reg")
    seq = TuiEventSequencer("t2-1-reg", clock=lambda: now[0])
    stop = threading.Event()
    cadence = tui_threading._RefreshCadence(stop)
    try:
        # Bind store in awake fast-tick mode (not parked, quiet < 2s).
        assert cadence.delay(runtime) == tui_threading.TUI_REFRESH_INTERVAL_SECONDS
        wakes = 0
        orig_set = cadence.signals.event.set

        def counting_set():
            nonlocal wakes
            wakes += 1
            return orig_set()

        cadence.signals.event.set = counting_set

        for k in range(1, 101):
            now[0] += 0.01
            runtime.store.publish(
                seq.emit(
                    "assistant_text",
                    "started" if k == 1 else "updated",
                    "a-stream",
                    {"text": f" tok{k}"},
                )
            )
        # On 298dce7be, all 100 token publishes call event.set() (wakes == 100).
        # With T2-1, awake fast-tick streaming causes 0 extra wake-ups.
        assert wakes == 0, f"expected 0 extra wake-ups for 100 awake tokens, got {wakes}"
    finally:
        stop.set()
        cadence.signals.close()
