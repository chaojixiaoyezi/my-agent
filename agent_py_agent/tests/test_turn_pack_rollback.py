"""停服导回后由独立 1208 工作树读取同一合成户，验证新打包的运行和前台任务。"""

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.models import TASK_LINK_PACK_ORIGIN
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_promotion import promote_current_conversation_task
from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
    ExternalizeToolOutputRequest,
    externalize_tool_output_record,
)
from agent_py_agent.agent.user_space.run_dir_pack import read_packed_run_files
from agent_py_agent.agent.user_space.task_record_pack import read_packed_task_files
from agent_py_agent.tests.test_fr_monitor_run_pack import (
    CHANNELS,
    R1208,
    _bodies,
    _maintain,
    _run,
    _toy_env,
)

_READ = """
import hashlib, json, sys
from pathlib import Path
from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_archive.artifact import reader
from agent_py_agent.agent.memory_archive.compact_tool_output_refs import tool_source_refs

assert Path(reader.__file__).resolve().is_relative_to(Path.cwd())
root, conversations, thread_id, task_id, refs = json.load(sys.stdin)
store = ConversationStore(Path(conversations), initialize=False)
link = store.tasks.load(task_id)
thread = store.threads.require(thread_id)
member = task_history.contains(store.storage.thread_path(thread_id), thread, task_id)
scope = dict(task_id=task_id, run_id=task_id, request_id=task_id)
rows = tool_source_refs(Path(root), scope)
outputs = {}
for ref in refs:
    result = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(
        root=Path(root), artifact_ref=ref, max_chars=0, **scope))
    outputs[ref] = hashlib.sha256(result["content"].encode()).hexdigest() if result["ok"] else result["error_code"]
print(json.dumps(dict(task=link.status if link else None, member=member, outputs=outputs,
                      calls=[row["call_id"] for row in rows["tool_calls"]],
                      external=[row["scoped_call_id"] for row in rows["tool_outputs"]])))
"""


@pytest.fixture(scope="module")
def release_1208(tmp_path_factory):
    base = tmp_path_factory.mktemp("reader").resolve()
    tree = base / "1208"
    repo = Path(__file__).resolve().parents[2]
    env = {"PATH": os.defpath, "HOME": str(base), "MY_AGENT_HOME": str(base / "data"),
           "PYTHONPATH": str(tree), "PYTHONNOUSERSITE": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(["git", "worktree", "add", "--quiet", "--detach", tree, R1208],
                   cwd=repo, env=env, timeout=90, check=True)
    try:
        assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, env=env, text=True).strip() == R1208
        yield tree, env
    finally:
        subprocess.run(["git", "worktree", "remove", tree], cwd=repo, env=env, timeout=90, check=True)


def _promote(env, store, thread, task):
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread}, task_id=task,
                             run_id=task, request_id=task, prompt="合成回合", root_user_prompt="合成回合",
                             host_channel_actor=None, source="gateway")
    agent = SimpleNamespace(root=Path(env.home.owner_workspace_dir), home_paths=env.home,
                            config=SimpleNamespace(run_task_workspace_enabled=True), conversation_store=store,
                            subagents=None, _current_run_params=params, _current_run_task_workspace="")
    link = promote_current_conversation_task(agent)
    assert link.pack_origin == TASK_LINK_PACK_ORIGIN and link.task_path
    return Path(link.task_path)


@pytest.mark.parametrize("channel", CHANNELS)
def test_packed_tools_and_promoted_link_visible_to_1208(tmp_path, monkeypatch, channel, release_1208):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    _, skeleton = _run(env, 1)
    store, thread = env.store, env.thread
    if channel == "feishu":
        store = ConversationStore(env.root / "workspace/runtime/workspaces/scoped/conversations")
        thread = store.threads.get_or_create({
            "canonical_user_id": env.identity.owner_id, "owner_id": env.home.owner_id,
            "owner_home": str(env.root), "channel": "feishu", "channel_conversation_id": "turn",
            "channel_user_id": env.identity.owner_id, "now": time.time(),
        }).thread_id
    task = "promoted-tool-turn"
    run = _promote(env, store, thread, task)
    refs = {}
    for call, output in (("small", "短结果"), ("json", "外置正文\n" * 1024), ("blob", "大正文\n" * 65536)):
        record = externalize_tool_output_record(ExternalizeToolOutputRequest(
            root=run / "work", tool="read_file", call_id=call, output=output, ok=True, status="ok",
            run_id=task, task_id=task, request_id=task, conversation_request_id=task, turn_id=task,
            attempt_id="attempt", force_externalize=call != "small", parameters={"path": "synthetic.txt"},
        ))
        if call != "small":
            refs[record["scoped_call_id"]] = hashlib.sha256(output.encode()).hexdigest()
    with store.tasks.transition_guard(task):
        store.tasks.update_status({"task_id": task, "status": "completed", "now": time.time()})
    history = task_history.history_root(store.storage.thread_path(thread))
    paths = (store.storage.task_path(task), history.joinpath(*task_history._member_parts(task)))
    tasks = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
    bodies = _bodies(run)
    assert any(p.endswith(".blob") for p in bodies)
    expected = dict(task="completed", member=True, outputs=refs, calls=["small"], external=list(refs))

    def read_old():
        tree, child = release_1208
        proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _READ], cwd=tree, env=child,
                              input=json.dumps([str(env.root), str(store.storage.root), thread, task, list(refs)]),
                              text=True, capture_output=True, timeout=90)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    assert read_old() == expected
    receipt = _maintain(env)
    assert receipt["packed_runs"] == 2 and not skeleton.exists() and not run.exists(), receipt
    assert all(not p.exists() for p in paths)
    files = {run / name: data for name, (data, _, _) in bodies.items()}
    assert read_packed_run_files(files) == files
    assert {p: row.data for p, row in read_packed_task_files(paths).items()} == {p: v[0] for p, v in tasks.items()}
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 0
    assert not skeleton.exists()
    assert read_old() == expected
    assert _bodies(run) == bodies
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths} == tasks
