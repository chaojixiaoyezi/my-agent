"""工作区换件只重读当前原件。状态、摘要和索引分别验证。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import store_tasks, task_promotion
from agent_py_agent.tests.test_tool_turn_workspace import _complete, _promote, _question


@pytest.mark.parametrize("kind", ["main", "user"])
def test_large_active_state_after_replacement(tmp_path, monkeypatch, kind):
    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    state = root / "work/state.json"
    current = json.loads(state.read_bytes())
    counts = []
    read = task_promotion._current_workspace
    load = env.store.tasks.load
    events = []

    def observe(*args):
        events.append("workspace")
        return read(*args)

    def loaded(key):
        events.append("task")
        return load(key)

    monkeypatch.setattr(task_promotion, "_current_workspace", observe)
    monkeypatch.setattr(env.store.tasks, "load", loaded)
    for n in (200, 2000):
        current["child_run_ids"] = [f"child-{i}" for i in range(n)]
        current["artifact_refs"] = [{"run_id": key, "summary": "已交付" * 174} for key in current["child_run_ids"]]
        tmp = state.with_suffix(".new")
        tmp.write_text(json.dumps(current, ensure_ascii=False))
        tmp.replace(state)
        if n == 2000:
            assert state.stat().st_size >= 3 * 1024 * 1024
        events.clear()
        assert _promote(env) is True
        counts.append(events.copy())
        for _ in range(4):
            assert _promote(env) is True
        assert events == counts[-1]
        assert json.loads(state.read_bytes()) == current
    assert counts == [["task", "workspace"]] * 2
    state.write_text(json.dumps(dict(current, primary_run_id="another-run"), ensure_ascii=False))
    assert _promote(env) is None
    state.write_text(json.dumps(current, ensure_ascii=False))
    assert _complete(env)
    final = json.loads(state.read_bytes())
    assert final["status"] == "DONE" and final["artifact_refs"] == current["artifact_refs"]


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("errors", ["index", "summary", "both"])
def test_independent_index_and_summary(tmp_path, monkeypatch, kind, errors, caplog):
    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    summary = root / "work/summaries/current_summary.md"
    summary.parent.mkdir()
    summary.write_text("- status: RUNNING\n- current_step: RUNNING\n保留摘要正文\n")
    calls = []
    publish = store_tasks._publish_task_workspace_index
    write = store_tasks._sync_task_workspace_summary_status

    def index(*args):
        calls.append("index")
        if errors in ("index", "both"):
            raise OSError("索引不可用")
        return publish(*args)

    def sync(*args):
        calls.append("summary")
        if errors in ("summary", "both"):
            raise OSError("摘要不可用")
        return write(*args)

    with monkeypatch.context() as patch:
        patch.setattr(store_tasks, "_publish_task_workspace_index", index)
        patch.setattr(store_tasks, "_sync_task_workspace_summary_status", sync)
        assert _complete(env)
    assert calls == ["index", "summary"]
    assert ("索引不可用" in caplog.text) == (errors != "summary")
    assert ("摘要不可用" in caplog.text) == (errors != "index")
    if errors == "both":
        assert caplog.text.index("索引不可用") < caplog.text.index("摘要不可用")
    done = "- status: DONE\n- current_step: DONE\n保留摘要正文\n"
    assert (summary.read_text() == done) == (errors == "index")
    env.store.tasks.update_status({"task_id": env.task, "status": "completed"})
    assert summary.read_text() == done
