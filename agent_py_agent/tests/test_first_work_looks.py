"""首个工具建立任务时共享原锁，换件后仍核对新状态。"""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.common import json_io, step_looks
from agent_py_agent.agent.user_space import run_workspace
from agent_py_agent.tests.test_tool_turn_workspace import _promote, _question


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("size", [1024, 10240])
@pytest.mark.parametrize("changed", [False, True])
def test_initial_state(tmp_path, monkeypatch, kind, size, changed):
    env = _question(tmp_path, kind, size)

    def bind(link):
        if changed:
            path = Path(link.task_path) / "work/state.json"
            path.write_text(json.dumps(dict(json.loads(path.read_bytes()), primary_run_id="other")))
        return True
    if kind == "user":
        monkeypatch.setattr(step_looks, "directory_without_links", lambda path: False)
    env.params.conversation_task_binding_callback = bind
    with (step_looks.one_step(),
          patch.object(json_io, "_open_private_lock_descriptor", wraps=json_io._open_private_lock_descriptor) as locks,
          patch.object(json_io, "_replace_with_retry", wraps=json_io._replace_with_retry) as writes,
          patch.object(run_workspace, "read_workspace_state_bytes", wraps=run_workspace.read_workspace_state_bytes) as read):
        link = _promote(env)
    state = Path(link.task_path) / "work/state.json"
    counts = (sum(c.args[0] == state.with_suffix(".json.lock") for c in locks.call_args_list),
              sum(c.args[1] == state for c in writes.call_args_list), read.call_count)
    print(kind, size, changed, counts)
    assert (env.params.work_tool_binding is None) == changed
    assert counts == (1, 1, 1 + changed)
