"""停服导回后由独立 1208 工作树读取同一合成户，验证新打包的运行和前台任务。"""

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import timedelta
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
from agent_py_agent.agent.user_space import owner_maintenance, task_record_pack
from agent_py_agent.agent.user_space.run_dir_pack import read_packed_run_files
from agent_py_agent.agent.user_space.storage_activation import Activation
from agent_py_agent.agent.user_space.task_record_pack import read_packed_task_files
from agent_py_agent.tests.test_fr_monitor_run_pack import (
    CHANNELS,
    NOW,
    R1208,
    _bodies,
    _maintain,
    _run,
    _toy_env,
)
from agent_py_agent.tests.test_fr_monitor_run_pack import env as env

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


def _settle_maintenance(env, *, now=NOW, ticks=64):
    receipt = _maintain(env, now=now, ticks=ticks)
    marker_path = Path(env.home.owner_home_dir) / "data" / "maintenance.json"
    for _ in range(ticks):
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        if marker.get("storage_maintenance", {}).get("task_record_pack", {}).get("pending") is not True:
            return receipt
        assert owner_maintenance.run_owner_retention_if_due(env.home, now=now.timestamp()).ran
    raise AssertionError(json.loads(marker_path.read_text(encoding="utf-8")))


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
    # 前台的工具也可能写在户级目录。任务对的导回不依赖这个运行自身是否含工具输出。
    other = "promoted-without-run-output"
    plain = _promote(env, store, thread, other)
    with store.tasks.transition_guard(other):
        store.tasks.update_status({"task_id": other, "status": "completed", "now": time.time()})
    # 调度首次建链同样带标记，但不绑定晋升路径。旧版仍不应看到这份监控任务对。
    scheduled = "srun_" + "1" * 32
    with store.tasks.transition_guard(scheduled):
        store.tasks.bind({"thread_id": thread, "task_id": scheduled, "goal": "合成调度"},
                         pack_origin=TASK_LINK_PACK_ORIGIN)
        store.tasks.update_status({"task_id": scheduled, "status": "completed", "now": time.time()})
    history = task_history.history_root(store.storage.thread_path(thread))

    def link_files(key):
        return store.storage.task_path(key), history.joinpath(*task_history._member_parts(key))

    paths = (*link_files(task), *link_files(other))
    scheduled_paths = link_files(scheduled)
    tasks = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
    dirs = {p.relative_to(run): p.stat().st_mode for p in run.rglob("*") if p.is_dir()}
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
    receipt = _settle_maintenance(env)
    assert receipt["packed_runs"] == 3 and not any(p.exists() for p in (skeleton, plain, run)), receipt
    assert all(not p.exists() for p in (*paths, *scheduled_paths))
    assert set(read_packed_task_files(scheduled_paths)) == set(scheduled_paths)
    files = {run / name: data for name, (data, _, _) in bodies.items()}
    assert read_packed_run_files(files) == files
    assert {p: row.data for p, row in read_packed_task_files(paths).items()} == {p: v[0] for p, v in tasks.items()}
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 0
    # 无工具输出的运行也要导回，1208 才能读到它的状态；监控任务对仍不导回。
    assert skeleton.is_dir() and plain.is_dir() and not any(p.exists() for p in scheduled_paths)
    assert read_old() == expected
    assert _bodies(run) == bodies
    assert {p.relative_to(run): p.stat().st_mode for p in run.rglob("*") if p.is_dir()} == dirs
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths} == tasks

    # 导回时的水位属于上一代。二次升级不能让旧水位永久挡住本户后续打包。
    ctx.runner = Activation(ctx.home)
    wiring.finish(ctx)
    assert wiring.markers(env.root)[0] == "3"
    following = "next-promoted-turn"
    next_run = _promote(env, store, thread, following)
    with store.tasks.transition_guard(following):
        store.tasks.update_status({"task_id": following, "status": "completed", "now": time.time()})
    _settle_maintenance(env, now=NOW + timedelta(days=1))
    assert not next_run.exists()
    assert not store.storage.task_path(following).exists()
    assert store.tasks.load(following).status == "completed"


def test_promoted_turn_settles_across_task_record_pack_page_slice(env, monkeypatch):
    store, thread = env.store, env.thread
    if env.channel == "feishu":
        store = ConversationStore(env.root / "workspace/runtime/workspaces/scoped/conversations")
        thread = store.threads.get_or_create({
            "canonical_user_id": env.identity.owner_id, "owner_id": env.home.owner_id,
            "owner_home": str(env.root), "channel": "feishu", "channel_conversation_id": "turn",
            "channel_user_id": env.identity.owner_id, "now": time.time(),
        }).thread_id
    for name in ("promoted-tool-turn", "promoted-without-run-output", "next-promoted-turn"):
        next_run = _promote(env, store, thread, name)
        with store.tasks.transition_guard(name):
            store.tasks.update_status({"task_id": name, "status": "completed", "now": time.time()})
    monkeypatch.setattr(task_record_pack, "_TASK_RECORD_PACK_PAGE_MS", 0)
    _maintain(env, now=NOW + timedelta(days=1))
    assert not next_run.exists() and store.storage.task_path("next-promoted-turn").exists()
    _settle_maintenance(env, now=NOW + timedelta(days=1))
    assert not store.storage.task_path("next-promoted-turn").exists()
    assert store.tasks.load("next-promoted-turn").status == "completed"
