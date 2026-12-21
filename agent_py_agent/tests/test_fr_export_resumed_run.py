"""停服导回应见证已恢复的同一运行，不再要求它与旧包逐字相同。"""

import json
import subprocess
import sys

import pytest

from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
    ExternalizeToolOutputRequest,
    externalize_tool_output_record,
)
from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders
from agent_py_agent.agent.user_space.run_dir_pack import read_packed_run_file
from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    ensure_run_workspace,
)
from agent_py_agent.tests.test_fr_monitor_run_pack import (
    NOW,
    R1208,
    _bodies,
    _maintain,
    _run,
    _toy_env,
)

_READ_1208 = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.memory_archive.artifact.reader import ReadToolOutputArtifactRequest, read_tool_output_artifact
from agent_py_agent.agent.user_space import home_runtime_query

assert Path(home_runtime_query.__file__).resolve().is_relative_to(Path.cwd())
rows = []
for root, task, execution, ref in json.load(sys.stdin):
    work = Path(root) / 'work'
    row = home_runtime_query._task_workspace_payload(work / 'state.json')
    assert not row['state_load_error'] and not row['workspace_load_error']
    output = read_tool_output_artifact(ReadToolOutputArtifactRequest(
        work, ref, max_chars=0, run_id=execution, task_id=task, request_id=execution))
    assert output['ok'], output
    rows.append([row['state']['status'], row['workspace']['run_id'], output['content']])
print(json.dumps(rows))
"""


def _write_output(root, task, execution, call, text):
    return externalize_tool_output_record(ExternalizeToolOutputRequest(
        root=root / "work", tool="read_file", call_id=call, output=text, ok=True,
        run_id=execution, task_id=task, request_id=execution,
        attempt_id=execution, force_externalize=True,
    ))


def _resume(tmp_path, monkeypatch, *, new_execution, packed_peer=False):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, "local")
    wiring.finish(ctx)
    task, root = _run(env, 698)
    _write_output(root, task, task, "before", "原运行的合成工具输出")
    peer = None
    if packed_peer:
        peer_task, peer_root = _run(env, 699)
        peer_ref = _write_output(peer_root, peer_task, peer_task, "before", "只打包的合成工具输出")
        peer = (peer_root, peer_task, peer_ref["scoped_call_id"])
    state = root / "work/state.json"
    assert _maintain(env)["packed_runs"] == 1 + packed_peer and not root.exists()
    prior = read_packed_run_file(state)
    assert json.loads(prior)["status"] == "DONE"
    claim = env.store.claims.acquire({
        "thread_id": env.thread, "task_id": task, "reason": "resume", "now": NOW.timestamp(),
    })
    assert claim["status"] == "running"
    execution = f"{task}_resumed" if new_execution else task
    paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=env.root, template=f"runs/{{date}}/{root.name}", task_name="count-blue-tiles",
        user_prompt="Count blue tiles", request_id=execution, run_id=execution, task_id=task,
        owner_id=env.home.owner_id, owner_home=str(env.root), source="background_main_agent",
        created_at=f"{root.parent.name}T12:00:00+00:00", task_link_store="conversations",
    ))
    assert paths.root == root
    assert json.loads(state.read_bytes())["status"] == "RUNNING"
    assert read_packed_run_file(state) == prior
    return ctx, env, wiring, task, execution, root, peer


@pytest.mark.parametrize("new_execution", [False, True], ids=["same-execution", "new-execution"])
def test_export_witnesses_resumed_run_without_overwriting(tmp_path, monkeypatch, capsys, new_execution):
    ctx, env, wiring, task, execution, root, _ = _resume(tmp_path, monkeypatch, new_execution=new_execution)
    if new_execution:
        _write_output(root, task, execution, "after", "恢复运行后的合成工具输出")
    before = _bodies(root)
    identity = {name: (root / name).stat().st_ino for name in before}
    result = wiring.main(["storage", "export-back", "--all", "--json"])
    lines = capsys.readouterr().out.splitlines()
    assert result == 0, lines[-1]
    assert json.loads(lines[-1])["step"] == "handoff"
    assert wiring.markers(env.root) == ctx.before[wiring.LOCAL]
    assert _bodies(root) == before
    assert {name: (root / name).stat().st_ino for name in before} == identity


def test_incomplete_resumed_run_is_not_filled_from_old_pack(tmp_path, monkeypatch, capsys):
    _, env, wiring, _, _, root, _ = _resume(tmp_path, monkeypatch, new_execution=True)
    missing = root / "work/task.yaml"
    missing.unlink()
    before = _bodies(root)
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 1
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["source_issue"] == {
        "code": "EXPORT_DOMAIN_RUN_SOURCE_INCOMPLETE", "relative": missing.relative_to(env.root).as_posix(), "count": 1,
    }
    assert result["gateway"] == "unchanged"
    assert wiring.markers(env.root)[0] == "3"
    assert not missing.exists() and _bodies(root) == before


def test_conflicting_resumed_history_is_preserved(tmp_path, monkeypatch, capsys):
    _, env, wiring, _, _, root, _ = _resume(tmp_path, monkeypatch, new_execution=True)
    timeline = root / "work/timeline.jsonl"
    rows = timeline.read_bytes().splitlines(keepends=True)
    timeline.write_bytes(b"".join(rows[1:]))
    before = _bodies(root)
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 1
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["source_issue"] == {
        "code": "EXPORT_DOMAIN_CONFLICT", "relative": timeline.relative_to(env.root).as_posix(), "count": 1,
    }
    assert result["gateway"] == "unchanged"
    assert wiring.markers(env.root)[0] == "3" and _bodies(root) == before


def test_1208_reads_resumed_and_packed_runs_after_same_owner_handoff(tmp_path, monkeypatch, capsys):
    ctx, env, wiring, task, execution, root, peer = _resume(
        tmp_path, monkeypatch, new_execution=True, packed_peer=True,
    )
    peer_root, peer_task, peer_ref = peer
    assert not peer_root.exists()
    ref = _write_output(root, task, execution, "after", "续跑的新合成工具输出")["scoped_call_id"]
    before = _bodies(root)
    result = wiring.main(["storage", "export-back", "--all", "--json"])
    lines = capsys.readouterr().out.splitlines()
    assert result == 0, lines[-1]
    assert wiring.markers(env.root) == ctx.before[wiring.LOCAL] and _bodies(root) == before
    args = [[str(root), task, execution, ref], [str(peer_root), peer_task, peer_task, peer_ref]]
    with FrozenReaders() as readers:
        tree, child_env = readers._tree(R1208)
        old = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _READ_1208], cwd=tree, env=child_env,
                             input=json.dumps(args), text=True, capture_output=True, timeout=90)
    assert old.returncode == 0, old.stderr
    assert json.loads(old.stdout) == [
        ["RUNNING", execution, "续跑的新合成工具输出"],
        ["DONE", peer_task, "只打包的合成工具输出"],
    ]
