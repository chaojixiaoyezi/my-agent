"""手动续跑按本人的精确任务编号找到散件和整目录包。"""
import json
import subprocess
import sys
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.user_space import storage_migration
from agent_py_agent.agent.user_space.home_indexes import (
    RunIndexRef,
    publish_workspace_refs,
    register_run_ref,
)
from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    FinishRunWorkspaceRequest,
    ensure_run_workspace,
    finish_run_workspace,
)
from agent_py_agent.cli.resume_loop import _load_task_facts
from agent_py_agent.tests._old_release_trees import release_1208
from agent_py_agent.tests.test_fr_monitor_run_pack import _page
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _activate, _home, _run


@pytest.mark.parametrize("channel", CHANNELS)
def test_resume_run_ref_after_pack(tmp_path, channel):
    env = _home(tmp_path, channel, "workspace")
    _activate(env)
    agent = SimpleNamespace(home_paths=env.home)
    key = _run(env, 7, workspace=True)
    work = env.works[key]
    register_run_ref(env.home, RunIndexRef(env.home.owner_id, key, key, work, "done"))
    before = _load_task_facts(agent, key)
    assert before and before["run_workspace"]["work_dir"] == str(work)
    assert _page(env, now=datetime.fromtimestamp(time.time() + 7200))["packed_runs"] == 1
    assert not work.exists()
    for ref in (key, str(work.parent), str(work)):
        assert _load_task_facts(agent, ref) == before
    assert not work.exists()


@pytest.mark.parametrize("channel", CHANNELS)
def test_resume_exact_task_and_owner(tmp_path, channel):
    env = _home(tmp_path, channel)
    agent = SimpleNamespace(home_paths=env.home)
    task, run = "letter-123", "execution-45"
    paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=env.root, template="runs/{date}/opaque", task_name="来信", user_prompt="来信",
        request_id="request", run_id=run, task_id=task, owner_id=env.home.owner_id, owner_home=str(env.root),
    ))
    assert publish_workspace_refs(env.home, task_id=task, run_id=run, root=paths.root)["status"] == "published"
    paths.task_yaml.write_bytes(b"")
    facts = _load_task_facts(agent, task)
    assert facts and facts["run_id"] == run and facts["task_id"] == task
    assert _load_task_facts(agent, run) is None
    assert _load_task_facts(agent, "letter") is None
    legacy = env.root / "tasks/2026-12-26/letter/work"
    legacy.mkdir(parents=True)
    (legacy / "task.yaml").write_text('task_id: "other"')
    (legacy / "run_workspace.json").write_text('{}')
    assert _load_task_facts(agent, "letter") is None
    assert _load_task_facts(agent, "other")["task_id"] == "other"
    foreign = env.home.root / "owners/local/neighbour/runs/2026-12-26/opaque/work"
    foreign.mkdir(parents=True)
    (foreign / "task.yaml").write_bytes(b"")
    (foreign / "run_workspace.json").write_text(json.dumps({"task_id": "neighbour"}))
    alias = env.root / "runs/2026-12-26/borrowed"
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(foreign.parent, target_is_directory=True)
    register_run_ref(env.home, RunIndexRef(env.home.owner_id, "wrong", "neighbour", foreign, "done"))
    for ref in ("neighbour", str(foreign.parent), str(alias)):
        assert _load_task_facts(agent, ref) is None
    paths.task_yaml.write_text('task_id: "elsewhere"')
    assert _load_task_facts(agent, task) is None


@pytest.mark.parametrize("channel", CHANNELS)
def test_1208_reads_recovered_work_and_link(tmp_path, channel):
    env = _home(tmp_path, channel)
    paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=env.root, template="runs/{date}/folder", task_name="核对", user_prompt="核对",
        request_id="q", run_id="r", task_id="job", owner_id=env.home.owner_id, owner_home=str(env.root),
    ))
    env.store.tasks.bind({"thread_id": env.thread, "task_id": "job", "goal": "核对"})
    paths.state_json.write_bytes(b"")
    assert finish_run_workspace(FinishRunWorkspaceRequest(root=paths.root, task_id="job", request_id="q", run_id="r"))
    storage_migration.update_manifest(env.root, lambda data: data["domains"].update(audit={"state": "detected"}))
    storage_migration.update_manifest(env.root, lambda data: data["domains"].update(tools={"state": "detected"}))
    # 在独立解释器从 1208 自己的代码树读，不把当前进程已导入的模块传进去。
    probe = """
import sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.cli import resume_loop
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import run_workspace, storage_migration
assert Path(resume_loop.__file__).is_relative_to(Path.cwd())
owner, root = map(Path, sys.argv[1:])
agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=owner))
assert resume_loop._load_task_facts(agent, str(root))['task_id'] == 'job'
assert run_workspace._read_json_object(root / 'work/state.json')['terminal_run_id'] == 'r'
assert ConversationStore(owner / 'conversations', initialize=False).tasks.load('job').goal == '核对'
assert storage_migration.read_manifest(owner)['revision'] == 2
"""
    subprocess.run([sys.executable, "-c", probe, str(env.root), str(paths.root)], cwd=release_1208(), check=True)
