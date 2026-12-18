"""主控 12-18 05:5x（甲）：真实路径跑出的监控运行按它自己的任务链接结算。

真实路径（SimpleAgent + 离线 Echo 档 + 调度入队 + 后台主代理，投递 none，同 fr_growth_harness 的
_monitors/_tick_monitors）跑完一轮后：state.json 一直是 RUNNING（链接没有 task_path，没人投影终态），
任务链接只在代理的工作区会话库（<owner>/workspace/runtime/workspaces/<scope>/conversations）。
红（717adb2e5）：运行页只认终态 state.json、只读户级会话库，这些运行一个都不结算（kept: run_open）。
绿：链接关闭且静止、调度不持有、写者不忙，宽限后有索引的运行退 6 把锁，纯骨架的整目录打包；链接未关、
缺链接、调度持有、两处都有链接的运行原样留着。回退真实 1208/1117 照常，重新升级读回已打包的运行。
本文件不手写 DONE，也不手工在户级会话库关链接。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.test_fr_monitor_run_pack import (
    CHANNELS,
    NOW,
    _bodies,
    _convert_for_1117,
    _files,
    _maintain,
    _old,
    _readers,
    _toy_env,
    releases,  # noqa: F401  (module fixture: real 1208 from Git objects, real 1117 export)
)

_ECHO = "00000000-0000-4000-8000-000000000001"


def _real_runs(env, base, count):
    """产品真实路径一次跑 count 轮一次性监控；返回 [(job, run, root)] 与代理工作区会话库目录。"""
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )
    from agent_py_agent.agent.conversation.channels import FakeDeliveryService
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation

    ident = env.identity
    config = AgentConfig(model_backend="echo", enable_plugins=False, my_agent_home=str(env.home.root),
                         my_agent_owner_provider=ident.provider, my_agent_owner_kind=ident.owner_kind,
                         my_agent_owner_id=ident.owner_id, enable_self_learning=False, mcp_servers={},
                         memory_curator_enabled=False, memory_compact_remote_enabled=False)
    main = home_paths_with_owner(ensure_my_agent_home(env.home.root),
                                 resolve_owner_home(env.home.root, OwnerIdentity.local_main()))
    host = SimpleNamespace(home_paths=main, config=config)
    execute_model_profile_operation(host, "add", {"profile_id": _ECHO, "profile": {
        "transport": "offline", "model_backend": "echo", "capability": "agentic", "model_name": "fixture-echo"}})
    for operation in ("set_default", "set_initial"):
        execute_model_profile_operation(host, operation, {"profile_id": _ECHO})
    before = {run for day in (env.root / "runs").glob("*") for run in day.glob("*")}
    agent = SimpleAgent(config, base)
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    agent.delivery_service = FakeDeliveryService()
    try:
        assert Path(agent.home_paths.owner_home_dir) == env.root
        now = time.time()
        store = agent.conversation_store
        thread = store.threads.get_or_create({
            "channel": "tui" if env.channel == "local" else "feishu", "channel_conversation_id": "monitor",
            "canonical_user_id": ident.owner_id, "channel_user_id": ident.owner_id,
            "owner_id": agent.home_paths.owner_id, "owner_home": str(env.root), "workspace_root": str(base),
            "now": now - 120}).thread_id
        for i in range(count):
            agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
                name=f"synthetic monitor {i}", prompt=f"Report synthetic status {i}.", thread_id=thread,
                source_thread_id=thread, now=now - 60, schedule={"kind": "at", "at": now - 1, "timezone": "UTC"},
                delivery={"mode": "none"}))
        runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=agent.delivery_service)
        scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": runtime.store,
                                                 "scheduler_service": agent.scheduler_service})
        agent.scheduler_service.enqueue_ready_runs(now=now)
        for step in range(4 * count + 4):
            scheduler.tick(now=now + step)
            rows, errors = agent.scheduler_repository.history()
            if len(rows) == count and all(row["status"] == "done" for row in rows):
                break
        assert not errors and sorted(row["status"] for row in rows) == ["done"] * count, [
            (row["status"], row.get("error_code")) for row in rows]
        conversations = Path(store.storage.root)
    finally:
        agent.scheduler_service.monitor_pool.shutdown()
    roots = {}
    for root in {run for day in (env.root / "runs").glob("*") for run in day.glob("*")} - before:
        roots[json.loads((root / "work" / "state.json").read_text())["task_id"]] = root
    made = sorted((row["job_id"], row["run_id"], roots[row["run_id"]]) for row in rows)
    for _, run, root in made:
        # 真实路径今天的样子：state.json 留 RUNNING；任务链接已关，只在代理工作区会话库，户级会话库没有。
        assert json.loads((root / "work" / "state.json").read_text())["status"] == "RUNNING"
        assert ConversationStore(conversations, initialize=False).tasks.load(run).status == "completed"
        assert env.store.tasks.load(run) is None
    assert conversations.parent.parent == env.root / "workspace" / "runtime" / "workspaces"
    return made, conversations


def _layout(root):
    """目录（含空目录）与权限、正文的字节/mtime/权限；锁是写者按需重建的空侧件，不算。"""
    dirs = {p.relative_to(root).as_posix(): p.stat().st_mode & 0o777 for p in root.rglob("*") if p.is_dir()}
    return dirs, _bodies(root)


def _locks(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*.lock"))


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("name", ["1208", "1117"])
def test_settled_real_runs_retire_or_pack_by_their_workspace_link_and_survive_rollback(
        tmp_path, monkeypatch, channel, name, releases):  # noqa: F811
    release = releases[name]
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    old_roots = [Path(_old(release, env, "write", task="old_task_0", key=f"old{0:021d}")["root"])]
    old_before = {root: _bodies(root) for root in old_roots}
    wiring.finish(ctx)
    ((job_a, run_a, a), (job_b, run_b, b)), _ = _real_runs(env, tmp_path, 2)
    # a：留存回收工具输出后只剩两层空目录（纯骨架）；b：一次工具调用的索引还在（不是骨架，只退锁）。
    (a / "work" / "blobs" / "tool_outputs").mkdir(mode=0o700, parents=True)
    os.chmod(a / "work" / "blobs", 0o700)
    index = b / "work" / "blobs" / "tool_outputs"
    index.mkdir(mode=0o700, parents=True)
    (index / "index.jsonl").write_text('{"tool_call_id": "synthetic"}\n')
    (index / "index.jsonl.lock").touch(mode=0o600)
    layout_a, bodies_b, locks_b = _layout(a), _bodies(b), _locks(b)
    assert len(locks_b) == 9
    answers = _readers(env, [(run_a, a)])
    # 宽限之后的下一次日常维护：a 整目录打包，b 退 6 把锁（state.json、timeline.jsonl 两把与索引锁留下）。
    receipt = _maintain(env, now=NOW + timedelta(days=1))
    assert receipt["packed_runs"] == 1 and receipt["retired"] == 6 and not a.exists(), receipt
    assert _bodies(b) == bodies_b
    assert _locks(b) == ["work/blobs/tool_outputs/index.jsonl.lock", "work/state.json.lock",
                         "work/timeline.jsonl.lock"]
    assert {root: _bodies(root) for root in old_roots} == old_before
    # 回退：真实 export-back --all 交接回旧代；1117 另做离线转换。
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    if name == "1117":
        _convert_for_1117(env)
    seen = _old(release, env, "probe", now=(NOW + timedelta(days=3)).timestamp(), run=run_a,
                product_scheduler=True)
    # 旧版：维护跑完；不重跑（没有新预约、没有等待或活跃的一轮）；不重发（投递待发为 0）；不删（正文不变）；
    # 两个监控各记一轮 done；/status 列出旧运行和仍散着的 b，已打包的 a 看不到（主人 12-17 允许）。
    assert seen["maintenance"][0] is True and seen["maintenance"][1] in ("success", "partial"), seen
    assert seen["reserved"] == 0 and seen["waiting"] == [0, 0] and seen["active"] is False, seen
    assert seen["pending_before"] == seen["pending_after"] == 0, seen
    assert sorted(seen["jobs"][:-1]) == sorted([[job_a, 1], [job_b, 1]]) and seen["jobs"][-1] == 0, seen
    assert [run_a, "done"] in seen["history"] and [run_b, "done"] in seen["history"], seen
    assert seen["history"][-1] == 0, seen
    assert seen["status"] == sorted([[root.name, "DONE", False] for root in old_roots]
                                    + [[b.name, "RUNNING", False]]), seen
    assert {root: _bodies(root) for root in old_roots} == old_before
    assert _bodies(b) == bodies_b and not a.exists()
    # 重新升级：新版读回已打包的 a，答案与打包前一致；放回逐项一致（含两层空目录与权限）。
    wiring.finish(ctx)
    assert _readers(env, [(run_a, a)]) == answers
    from agent_py_agent.agent.user_space import restore_packed_run

    assert restore_packed_run(a) is True
    assert _layout(a) == layout_a


@pytest.mark.parametrize("channel", CHANNELS)
def test_open_missing_busy_or_doubled_links_keep_real_runs_whole(tmp_path, monkeypatch, channel):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    runs, conversations = _real_runs(env, tmp_path, 4)
    (_, reopened, _), (_, missing, _), (busy_job, busy, _), (_, doubled, _) = runs
    store = ConversationStore(conversations, initialize=False)
    # 未关：用户可续的 interrupted（链接自己的写者改）。
    with store.tasks.transition_guard(reopened):
        assert store.tasks.update_status({"task_id": reopened, "status": "interrupted",
                                          "now": time.time()}).status == "interrupted"
    # 缺链接：哪个会话库都没有（普查 12/57）。
    os.unlink(store.storage.task_path(missing))
    # 调度仍持有：这个监控的一次停止还挂着这一轮。
    store_json = env.root / "data" / "scheduler" / "store.json"
    scheduler = json.loads(store_json.read_text())
    scheduler["jobs"][busy_job]["cancel_pending_run_ids"] = [busy]
    store_json.write_text(json.dumps(scheduler))
    # 两处都有：另一个工作区会话库里也有同一条链接。
    other = conversations.parent.parent / "other-000000000000" / "conversations" / "tasks"
    other.mkdir(parents=True)
    shutil.copy2(store.storage.task_path(doubled), other / f"{doubled}.json")
    before = {root: (_files(root), _bodies(root)) for _, _, root in runs}
    receipt = _maintain(env, now=NOW + timedelta(days=1))
    assert receipt["packed_runs"] == 0 and receipt["retired"] == 0, receipt
    assert {key: receipt["kept"].get(key) for key in ("task_open", "task_unverified", "scheduler_pending",
                                                      "task_ambiguous")} == dict.fromkeys(
        ("task_open", "task_unverified", "scheduler_pending", "task_ambiguous"), 1), receipt
    assert {root: (_files(root), _bodies(root)) for _, _, root in runs} == before


def test_a_page_probes_the_owners_workspace_stores_within_its_bounds(tmp_path):
    """找链接：户级库优先；否则恰好一个工作区库；探测计入本页额度，工作区过多或额度用完就留着。"""
    owner = tmp_path / "owner"
    scopes = owner / "workspace" / "runtime" / "workspaces"

    def link(scope, task):
        path = scopes / scope / "conversations" / "tasks" / f"{task}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")

    for i in range(4):
        (scopes / f"scope-{i}").mkdir(parents=True)
    link("scope-2", "run_one")
    link("scope-1", "run_two")
    link("scope-3", "run_two")
    links = owner_maintenance._RunTaskLinks(owner, owner / "workspace")
    store, reason = links.store_for("run_one")
    assert reason == "" and Path(store.storage.root) == scopes / "scope-2" / "conversations"
    assert links.store_for("run_two") == (None, "task_ambiguous")
    assert links.store_for("run_none") == (None, "task_unverified")
    assert links.probes == 12  # 每个任务探 4 个工作区
    links.probes = owner_maintenance._RUN_LINK_PROBES_PER_PAGE_COUNT - 2
    assert links.store_for("run_one") == (None, "link_probe_budget")
    for i in range(4, owner_maintenance._RUN_LINK_SCOPES_MAX_DIRS + 1):
        (scopes / f"scope-{i}").mkdir()
    assert owner_maintenance._RunTaskLinks(owner, owner / "workspace").store_for("run_one") == (
        None, "link_scopes_over_bound")
