"""运行状态可从同次运行恢复，留存预览只读且不混用别的运行。"""
import json
import time
from datetime import datetime

import pytest

from agent_py_agent.agent.conversation.models import ThreadTaskLink
from agent_py_agent.agent.conversation.store_tasks import sync_task_workspace_status
from agent_py_agent.agent.memory_store.retention import plan_owner_retention
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import run_workspace as ws
from agent_py_agent.agent.user_space.owner_maintenance import _run_workspace_lock_page
from agent_py_agent.tests.test_ask_flush import _sync_count
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home
from agent_py_agent.tests.test_memory_retention_runs import OLD, task


@pytest.mark.parametrize("channel", CHANNELS)
def test_state_rebuild_and_retention(tmp_path, monkeypatch, channel):
    env = _home(tmp_path, channel)
    now = time.time()
    root = env.root / "runs" / datetime.fromtimestamp(now).date().isoformat() / "project"
    request = ws.EnsureRunWorkspaceRequest(home=env.root, template="", task_name="核对", user_prompt="核对",
        owner_home=str(env.root), owner_id=env.home.owner_id, task_id="task", run_id="run", request_id="req")
    paths = ws.activate_run_workspace(root, request)
    identity = paths.workspace_json.read_bytes()
    state = paths.state_json
    finish = ws.FinishRunWorkspaceRequest(root=root, task_id="task", run_id="run", request_id="req")
    state.write_bytes(b"")
    with monkeypatch.context() as patch:
        calls = _sync_count(patch)
        ws.activate_run_workspace(root, request)
        assert not calls
        assert json.loads(state.read_bytes())["primary_run_id"] == "run"
    state.write_bytes(b"")
    sync_task_workspace_status(ThreadTaskLink(env.thread, "other", "", task_path=str(root)),
                               now, owner_home=str(env.root))
    assert state.read_bytes() == b""
    sync_task_workspace_status(ThreadTaskLink(env.thread, "task", "", "blocked", task_path=str(root)),
                               now, owner_home=str(env.root))
    assert json.loads(state.read_bytes())["status"] == "BLOCKED"
    state.write_bytes(b"")
    assert ws.finish_run_workspace(finish)
    assert json.loads(state.read_bytes())["terminal_run_id"] == "run"
    state.write_bytes(b"")
    other = task(env.home.owner_runs_dir, "expired", "DONE", OLD)
    plan = plan_owner_retention(env.home)
    assert not plan.errors, plan.errors
    assert other in {action.path for action in plan.actions}
    assert state.read_bytes() == b""
    _run_workspace_lock_page(env.home, plan, now + 7200, {}, {})
    assert json.loads(state.read_bytes())["status"] == "DONE"
    # 别轮的结束事件不可复用。普通会话只在本轮运行和当前尝试都已结束后恢复终态。
    latest = json.loads(paths.timeline_jsonl.read_bytes().splitlines()[-1])
    paths.timeline_jsonl.write_text(json.dumps(dict(latest, run_id="elsewhere")))
    state.write_bytes(b"")
    _run_workspace_lock_page(env.home, plan, now + 7200, {}, {})
    assert json.loads(state.read_bytes())["status"] == "RUNNING"
    repo = RuntimeRepository(env.root / "runtime.db")
    run = repo.record_run_creation(owner_id=env.home.owner_id, run_id="run", conversation_task_id="task")
    repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="failed")
    state.write_bytes(b"")
    _run_workspace_lock_page(env.home, plan, now + 7200, {}, {})
    assert json.loads(state.read_bytes())["status"] == "FAILED"
    state.write_bytes(b"{")
    ws.activate_run_workspace(root, request)
    assert ws.finish_run_workspace(finish) is None
    assert state.read_bytes() == b"{" and paths.workspace_json.read_bytes() == identity
    assert plan_owner_retention(env.home).errors
