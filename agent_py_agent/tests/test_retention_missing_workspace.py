"""留存已走到普通任务和旧运行时，丢失的状态名也可按原结束证明恢复。"""
import json

import pytest

from agent_py_agent.agent.memory_store.retention import apply_owner_retention, plan_owner_retention
from agent_py_agent.agent.user_space import run_workspace as ws
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home
from agent_py_agent.tests.test_memory_retention_runs import set_policy
from agent_py_agent.tests.test_workspace_missing_state import workspace


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("folder", ["tasks", "runs"])
@pytest.mark.parametrize("case", ["ended", "ongoing", "held", "reused"])
def test_missing_state_on_retention_page(tmp_path, monkeypatch, channel, folder, case):
    env = _home(tmp_path, channel)
    paths, finish = workspace(env, folder, "2025-01-02")
    if case != "ongoing":
        assert ws.finish_run_workspace(finish)
    if case == "held":
        set_policy(env.home, legal_hold_task_ids=["task"])
    path = paths.state_json
    path.unlink()
    lock = path.with_suffix(".json.lock")
    lock.unlink(missing_ok=True)
    preview = plan_owner_retention(env.home)
    assert not path.exists() and not lock.exists()
    seen = []
    repair = ws.repair_empty_workspace_state

    def observe(target, owner, **options):
        seen.append(target)
        if case == "reused":
            frozen = json.loads(paths.workspace_json.read_bytes())
            paths.workspace_json.write_text(json.dumps(dict(frozen, run_id="new")))
            assert ws.finish_run_workspace(ws.FinishRunWorkspaceRequest(
                root=paths.root, task_id="task", run_id="new", request_id="request"))
            path.unlink()
        return repair(target, owner, **options)

    monkeypatch.setattr(ws, "repair_empty_workspace_state", observe)
    report = apply_owner_retention(env.home)
    if case == "ended":
        assert seen == [path] and path.is_file()
        state = json.loads(path.read_bytes())
        assert (state["task_id"], state["terminal_run_id"], state["status"]) == ("task", "run", "DONE")
    else:
        assert not path.exists()
        if case == "reused":
            assert seen == [path]
        else:
            assert not lock.exists()
            if case == "held":
                assert not seen
    assert not preview.errors and not report.errors
