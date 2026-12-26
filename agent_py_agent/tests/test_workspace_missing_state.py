"""目录项丢失时，只有同次结束证明可以补回状态，月段原件优先。"""
import json
import time
from dataclasses import replace
from datetime import datetime

import pytest

from agent_py_agent.agent.conversation.models import ThreadTaskLink
from agent_py_agent.agent.conversation.store_tasks import sync_task_workspace_status
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import run_workspace as ws
from agent_py_agent.tests.test_fr_monitor_run_pack import _page
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _activate, _home, _run


def workspace(env, folder="runs", day=None):
    root = env.root / folder / (day or datetime.now().date().isoformat()) / "project"
    paths = ws.activate_run_workspace(root, ws.EnsureRunWorkspaceRequest(
        home=env.root, template="", task_name="核对", user_prompt="核对", owner_home=str(env.root),
        owner_id=env.home.owner_id, task_id="task", run_id="run", request_id="request",
    ))
    finish = ws.FinishRunWorkspaceRequest(root=root, task_id="task", run_id="run", request_id="request")
    return paths, finish


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("entry", ["finish", "sync", "page"])
def test_missing_name_requires_matching_end(tmp_path, channel, entry):
    env = _home(tmp_path, channel)
    paths, finish = workspace(env)
    state = paths.state_json
    state.unlink()
    now = time.time()
    link = ThreadTaskLink(env.thread, "task", "", "completed", task_path=str(paths.root))
    assert ws.finish_run_workspace(replace(finish, run_id="elsewhere")) is None
    sync_task_workspace_status(link, now, owner_home=str(env.root))
    _page(env, now=datetime.fromtimestamp(now + 7200))
    assert not state.exists()
    if entry == "finish":
        assert ws.finish_run_workspace(finish)
    else:
        repo = RuntimeRepository(env.root / "runtime.db")
        run = repo.record_run_creation(owner_id=env.home.owner_id, run_id="run", conversation_task_id="task")
        repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="done")
        if entry == "sync":
            sync_task_workspace_status(link, now, owner_home=str(env.root))
        else:
            _page(env, now=datetime.fromtimestamp(now + 7200))
    assert state.is_file()
    payload = json.loads(state.read_bytes())
    assert (payload["status"], payload["terminal_run_id"], payload["task_id"]) == ("DONE", "run", "task")


@pytest.mark.parametrize("channel", CHANNELS)
def test_do_not_replace_packed_state(tmp_path, channel):
    env = _home(tmp_path, channel, "workspace")
    _activate(env)
    key = _run(env, 7, workspace=True)
    work = env.works[key]
    frozen = (work / "run_workspace.json").read_bytes()
    assert _page(env, now=datetime.fromtimestamp(time.time() + 7200))["packed_runs"] == 1
    work.mkdir(parents=True)
    (work / "run_workspace.json").write_bytes(frozen)
    assert ws.finish_run_workspace(ws.FinishRunWorkspaceRequest(
        root=work.parent, task_id=key, run_id=key, request_id=key, status="FAILED",
    )) is None
    assert not (work / "state.json").exists()


@pytest.mark.parametrize("channel", CHANNELS)
def test_missing_state_rejects_foreign_identity_and_conflicting_end(tmp_path, channel):
    env = _home(tmp_path, channel)
    paths, finish = workspace(env)
    assert ws.finish_run_workspace(finish)
    paths.state_json.unlink()
    link = ThreadTaskLink(env.thread, "task", "", "failed", task_path=str(paths.root))
    sync_task_workspace_status(link, time.time(), owner_home=str(env.root))
    assert not paths.state_json.exists()
    frozen = json.loads(paths.workspace_json.read_bytes())
    paths.workspace_json.write_text(json.dumps(dict(frozen, owner_id="local/elsewhere")))
    assert ws.finish_run_workspace(finish) is None
    assert not ws.repair_empty_workspace_state(paths.state_json, env.root)
    assert not paths.state_json.exists()
