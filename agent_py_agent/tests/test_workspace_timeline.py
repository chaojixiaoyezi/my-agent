"""所有首写者在原时间线锁内保存父任务首行。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.run_task_workspace_writer import _publish_sandbox_tmp_outputs
from agent_py_agent.agent.memory_archive.task_workspace import ensure_subagent_task_workspace
from agent_py_agent.agent.subagents.model_task import SubAgentTask
from agent_py_agent.tests.test_tool_turn_workspace import _promote, _question


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("first", ["child", "sandbox", "empty"])
def test_parent_event_precedes_first_append(tmp_path, kind, first):
    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    timeline = root / "work/timeline.jsonl"
    assert not timeline.exists()
    identity = json.loads((root / "work/run_workspace.json").read_bytes())
    if first == "sandbox":
        scratch = root / "work/.sandbox-tmp"
        scratch.mkdir()
        (scratch / "data.txt").write_text("内容")
        assert _publish_sandbox_tmp_outputs(root, env.task)
    elif first == "empty":
        timeline.touch()
    child = SubAgentTask(id="child", root_id=env.task, parent_id=env.task, depth=1, goal="核对结果",
                         thought="", plan=[], status="RUNNING", attributes={"run_workspace": {"task_root": str(root)}})
    for _ in range(2):
        paths = ensure_subagent_task_workspace(workspace=env.owner, task=child)
        assert paths.timeline_jsonl == timeline
    rows = [json.loads(row) for row in timeline.read_text().splitlines()]
    assert rows[0]["event_type"] == "run_workspace_saved"
    assert rows[0]["run_id"] == rows[0]["task_id"] == env.task
    assert rows[0]["created_at"] == identity["updated_at"]
    assert rows[-1]["event"] == "task_workspace_synced" and rows[-1]["run_id"] == "child"
    assert len(rows) == (3 if first == "sandbox" else 2)
    if first == "sandbox":
        assert rows[1]["event_type"] == "sandbox_tmp_published"
