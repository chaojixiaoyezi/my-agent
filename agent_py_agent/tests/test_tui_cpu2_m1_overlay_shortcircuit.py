"""M-1: overlay short-circuits when permission is None without changing rendered output."""
from __future__ import annotations

from unittest.mock import Mock

from agent_py_agent.agent.contracts.tool_approval import build_tool_approval_request
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.cli.chat_parts import tui_view
from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext, render_tui_snapshot
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_transcript import TuiTranscriptModeState
from agent_py_agent.cli.chat_parts.tui_view import _flatten_lines, make_tui_transcript_view


def _make_context_factory(runtime: TuiRuntime):
    def make_context(width: int) -> TuiRenderContext:
        snap = runtime.store.snapshot()
        return TuiRenderContext(
            width=width,
            agent_name="my-agent",
            model_name="synthetic-model",
            workspace="/tmp/synthetic",
            spinner_index=0,
            now=1700000010.0,
            status_started_at=snap.status.started_at,
            status_last_event_at=snap.status.last_event_at,
        )

    return make_context


def _sample_permission_request(request_id: str = "req-m1"):
    call = ToolCall(
        call_id="call-m1",
        tool_name="run_command",
        arguments={"command": "echo synthetic"},
        source_protocol="native",
        schema_hash="sha256:m1-fixture",
        run_id="run-m1",
        turn_id="turn-m1",
        attempt_id="attempt-m1",
    )
    return build_tool_approval_request(
        call,
        request_id=request_id,
        round_number=1,
        call_index=1,
        description="run_command(echo synthetic)",
    )


def test_overlay_with_permission_prompt_matches_full_render():
    root = TuiRuntime("m1-perm")
    root.enqueue_prompt("req-m1", "run synthetic command", queued=False)
    turn = root.begin_turn("req-m1")
    req = _sample_permission_request("req-m1")
    assert turn.on_gateway_event({"kind": "permission_requested", "permission": req.to_dict()})
    assert root.store.snapshot().permission is not None

    ctx_factory = _make_context_factory(root)
    transcript_state = TuiTranscriptModeState()
    view = make_tui_transcript_view(root.store, ctx_factory, transcript_state=transcript_state)
    view.provider.frame(100)

    expected_frame = render_tui_snapshot(root.store.snapshot(), ctx_factory(100))
    expected_lines = expected_frame.overlay_lines
    assert len(expected_lines) > 0
    expected_text = _flatten_lines(expected_lines)

    assert view.overlay_line_count() == len(expected_lines)
    assert view.overlay_control.text() == expected_text

    # Switching main provider to a child subagent store must still show the root permission overlay.
    child = TuiRuntime("m1-child")
    view.set_state_store(child.store)
    view.provider.frame(100)
    assert view.overlay_line_count() == len(expected_lines)
    assert view.overlay_control.text() == expected_text

    # Resolving the permission returns to empty overlay.
    assert root.resolve_permission(req.permission_id, "approved")
    assert root.store.snapshot().permission is None
    assert view.overlay_line_count() == 0
    assert view.overlay_control.text() == []


def test_overlay_without_permission_matches_empty_text():
    root = TuiRuntime("m1-empty")
    root.enqueue_prompt("req-empty", "hello", queued=False)
    turn = root.begin_turn("req-empty")
    turn.write_model("streaming reply", public_stream=True)

    ctx_factory = _make_context_factory(root)
    view = make_tui_transcript_view(root.store, ctx_factory, transcript_state=TuiTranscriptModeState())
    main_frame = view.provider.frame(100)
    assert main_frame.overlay_lines == ()
    assert view.overlay_line_count() == 0
    assert view.overlay_control.text() == []


def test_regression_no_permission_renders_once_not_twice(monkeypatch):
    root = TuiRuntime("m1-reg")
    root.enqueue_prompt("req-reg", "hello", queued=False)
    turn = root.begin_turn("req-reg")
    turn.write_model("streaming token 1", public_stream=True)

    ctx_factory = _make_context_factory(root)
    view = make_tui_transcript_view(root.store, ctx_factory, transcript_state=TuiTranscriptModeState())

    render_spy = Mock(wraps=tui_view.render_tui_snapshot)
    monkeypatch.setattr(tui_view, "render_tui_snapshot", render_spy)

    # One redraw cycle: main transcript frame + overlay height + overlay text.
    main_frame = view.provider.frame(100)
    assert main_frame.overlay_lines == ()
    assert view.overlay_line_count() == 0
    assert view.overlay_control.text() == []

    # On 298dce7be, overlay_provider renders a second full frame (call_count == 2).
    # With M-1, permission is None so overlay_provider is skipped (call_count == 1).
    assert render_spy.call_count == 1, f"expected 1 render without permission, got {render_spy.call_count}"
