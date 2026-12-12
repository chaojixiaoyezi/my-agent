"""Workstream W7C: runtime notice styling and footer badge coexistence."""
from __future__ import annotations

from agent_py_agent.cli.chat_parts.tui_block_renderer import (
    TuiRenderContext,
    fragments_text,
    render_tui_snapshot,
)
from agent_py_agent.cli.chat_parts.tui_runtime import (
    TuiRuntime,
    TuiTurnEventAdapter,
    _consume_gateway_turn_event,
)


# ---------------------------------------------------------------------------
# Requirement 5: runtime_notice yellow styling & badge coexistence
# ---------------------------------------------------------------------------
def test_runtime_notice_yellow_styling_and_badge_coexistence():
    runtime = TuiRuntime("test-notice-sess")
    adapter = TuiTurnEventAdapter(runtime, "req-notice-01")

    # Dispatch runtime_notice event
    notice_event = {
        "level": "warning",
        "notice_kind": "warning",
        "error_code": "POST_TOOL_BOOKKEEPING_WARNING",
        "text": "⚠ 后台归档记录写入失败，当前工具结果已生效",
    }
    handled = _consume_gateway_turn_event(adapter, {"kind": "runtime_notice", "runtime_notice": notice_event})
    assert handled is True
    assert runtime.notice() == "⚠ 后台归档记录写入失败，当前工具结果已生效"
    assert runtime.notice_kind() == "warning"

    # Verify yellow styling in footer
    snapshot = runtime.store.snapshot()
    context = TuiRenderContext(
        width=120,
        notice=runtime.notice(),
        notice_kind=runtime.notice_kind(),
        background_process_count=3,
    )
    frame = render_tui_snapshot(snapshot, context)
    text = fragments_text(frame.footer)

    # Notice text and yellow style
    assert "⚠ 后台归档记录写入失败" in text
    has_warning_style = any(style == "class:tui-context-warning" for style, _ in frame.footer)
    assert has_warning_style, "Warning notice must have class:tui-context-warning style!"

    # Coexistence with right-aligned badge on wide terminal (width=120 >= 24 remaining)
    assert "⚡ 后台驻留 3 项" in text

    # On narrow terminal (width=25), badges are dropped to keep notice readable
    context_narrow = TuiRenderContext(
        width=25,
        notice="短通知",
        notice_kind="warning",
        background_process_count=3,
    )
    frame_narrow = render_tui_snapshot(snapshot, context_narrow)
    text_narrow = fragments_text(frame_narrow.footer)
    assert "短通知" in text_narrow
    assert "后台驻留" not in text_narrow
