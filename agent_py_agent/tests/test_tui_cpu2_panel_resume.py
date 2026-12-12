"""后台观察页：已选中的历史项在关闭期间不可被仅含活动项的投影覆盖。"""

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_process_view as processes
from agent_py_agent.cli.chat_parts import tui_threading
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime


# LLM: 只有进程列表和日志是替身；用实际导航和刷新入口验证重新进入后的选择及日志。
# 函数用途: 覆盖历史选择保留、历史过期回退和用户重新选择优先。
@pytest.mark.parametrize("mode", ["resume", "expired", "reselect"])
def test_reopen_after_closed_poll_restores_finished_selection(tmp_path, monkeypatch, mode):
    nav = TuiAgentNavigationState(TuiRuntime("panel-resume"))
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path, owner_id="local/main"))
    active = {"session_id": "bg-live", "alive": True, "wake_pending": False}
    finished = {"session_id": "bg-done", "alive": False, "wake_pending": False}
    history = [finished]
    scans = []

    def listing(_home, *, active_only, **kwargs):
        scans.append(active_only)
        rows = [active] if active_only else [active, *history]
        return {"projection_ok": True, "items": rows, "active_count": 1}

    def detail(_home, session_id, **kwargs):
        row = active if session_id == "bg-live" else finished
        return {**row, "log_tail": [f"log-{session_id}"]}

    def poll():
        tui_threading._refresh_background_watch(agent, nav, thread_id="thread")

    monkeypatch.setattr(processes, "list_background_processes", listing)
    monkeypatch.setattr(processes, "inspect_background_process", detail)
    poll()
    assert nav.move_selection(1) and nav.enter_selected()
    poll()
    assert nav.move_selection(1) and nav.snapshot().selected_run_id == "bg:bg-done"
    assert nav.back()
    poll()
    if mode == "expired":
        history.clear()
    assert nav.move_selection(1) and nav.enter_selected()
    if mode == "reselect":
        assert nav.move_selection(-1)
    poll()
    assert scans == [True, False, True, False]
    expected = "bg-done" if mode == "resume" else "bg-live"
    assert nav.snapshot().selected_run_id == f"bg:{expected}"
    if mode == "resume":
        block = next(b for b in nav.active_runtime().store.snapshot().active_blocks if b.block_id == "background:watch")
        assert any(row["log_tail"] == ["log-bg-done"] for row in block.metadata["display"]["rows"])
