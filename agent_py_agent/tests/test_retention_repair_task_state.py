"""留存预览只读，执行页负责修复已遇到的普通任务与旧运行。"""
import json

import pytest

from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import (
    MemoryRetentionService,
    apply_owner_retention,
    plan_owner_retention,
)
from agent_py_agent.agent.user_space import run_workspace as ws
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home
from agent_py_agent.tests.test_memory_retention_runs import set_policy
from agent_py_agent.tests.test_workspace_missing_state import workspace


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("folder", ["tasks", "runs"])
def test_retention_page_repairs_seen_empty_state(tmp_path, channel, folder):
    env = _home(tmp_path, channel)
    paths, finish = workspace(env, folder, "2025-01-01")
    assert ws.finish_run_workspace(finish)
    paths.state_json.write_bytes(b"")
    preview = plan_owner_retention(env.home)
    assert not preview.errors and paths.state_json.read_bytes() == b""
    result = apply_owner_retention(env.home)
    assert not result.errors, result.errors
    assert paths.state_json.stat().st_size > 0
    payload = json.loads(paths.state_json.read_bytes())
    assert (payload["status"], payload["terminal_run_id"]) == ("DONE", "run")


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("change", ["same", "held", "new_run", "written"])
def test_retention_transition_checks_before_write(tmp_path, monkeypatch, channel, change):
    env = _home(tmp_path, channel)
    paths, finish = workspace(env, "tasks", "2025-01-02")
    assert ws.finish_run_workspace(finish)
    paths.state_json.write_bytes(b"")
    if change == "held":
        set_policy(env.home, legal_hold_task_ids=["task"])
    service = MemoryRetentionService(home_paths=env.home, candidates=CandidateService(env.home.owner_memory_candidates_jsonl))
    repair = ws.repair_empty_workspace_state
    visits = []
    admitted = False

    def observed(path, owner, **options):
        assert admitted
        visits.append(path)
        if change == "new_run":
            identity = json.loads(paths.workspace_json.read_bytes())
            paths.workspace_json.write_text(json.dumps(dict(identity, run_id="new")))
        elif change == "written":
            path.write_bytes(b'{"status":"PAUSED"}')
        return repair(path, owner, **options)

    def commit(operation):
        nonlocal admitted
        admitted = True
        try:
            return operation()
        finally:
            admitted = False

    monkeypatch.setattr(ws, "repair_empty_workspace_state", observed)
    result = service.apply(commit_transition=commit)
    assert not result.errors, result.errors
    assert visits == ([] if change == "held" else [paths.state_json])
    if change == "same":
        assert json.loads(paths.state_json.read_bytes())["terminal_run_id"] == "run"
    else:
        assert paths.state_json.read_bytes() == (b'{"status":"PAUSED"}' if change == "written" else b"")
