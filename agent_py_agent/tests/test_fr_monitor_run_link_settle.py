"""主控 12-18 05:5x（甲）：真实路径跑出的监控运行按它自己的任务链接结算。

真实路径（SimpleAgent + 离线 Echo 档 + 调度入队 + 后台主代理，投递 none，同 fr_growth_harness 的
_monitors/_tick_monitors）跑完一轮后：state.json 一直是 RUNNING（链接没有 task_path，没人投影终态），
任务链接只在代理的工作区会话库（<owner>/workspace/runtime/workspaces/<scope>/conversations）。
红（717adb2e5）：运行页只认终态 state.json、只读户级会话库，这些运行一个都不结算（kept: run_open）。
绿：链接关闭且静止、调度不持有、写者不忙，宽限后有索引的运行退 6 把锁，纯骨架的整目录打包；链接未关、
缺链接、调度持有的运行原样留着。回退真实 1208/1117 照常，重新升级读回已打包的运行。
主控 12-18 06:3x（不做防御）：运行只认身份里记的那一个会话库（task_link_store），不探别处、不退回户级库；
没记的、记错的留着并各自计数。本文件不手写 DONE，也不手工在户级会话库关链接。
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


def _real_runs(env, base, count, *, access_mode=None):
    """产品真实路径一次跑 count 轮一次性监控；返回 [(job, run, root)] 与代理工作区会话库目录。
    access_mode="full-access"（只对 local/main 生效）同 TUI 从项目目录启动：代理工作区就是 base，不是户根。"""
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
                         memory_curator_enabled=False, memory_compact_remote_enabled=False,
                         **({"access_mode": access_mode} if access_mode else {}))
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
    for _, _, root in made:
        # 本版建的运行记下链接所在的会话库（相对户根），运行目录页按它一次找到。
        identity = json.loads((root / "work" / "run_workspace.json").read_text())
        assert identity["task_link_store"] == conversations.relative_to(env.root).as_posix()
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
def test_open_missing_or_busy_links_keep_real_runs_whole(tmp_path, monkeypatch, channel):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    runs, conversations = _real_runs(env, tmp_path, 3)
    (_, reopened, _), (_, missing, _), (busy_job, busy, _) = runs
    store = ConversationStore(conversations, initialize=False)
    # 未关：用户可续的 interrupted（链接自己的写者改）。
    with store.tasks.transition_guard(reopened):
        assert store.tasks.update_status({"task_id": reopened, "status": "interrupted",
                                          "now": time.time()}).status == "interrupted"
    # 缺链接：指针指的会话库里没有，也没打包。
    os.unlink(store.storage.task_path(missing))
    # 调度仍持有：这个监控的一次停止还挂着这一轮。
    store_json = env.root / "data" / "scheduler" / "store.json"
    scheduler = json.loads(store_json.read_text())
    scheduler["jobs"][busy_job]["cancel_pending_run_ids"] = [busy]
    store_json.write_text(json.dumps(scheduler))
    before = {root: (_files(root), _bodies(root)) for _, _, root in runs}
    receipt = _maintain(env, now=NOW + timedelta(days=1))
    assert receipt["packed_runs"] == 0 and receipt["retired"] == 0, receipt
    assert {key: receipt["kept"].get(key) for key in ("task_open", "task_unverified", "scheduler_pending")} == dict.fromkeys(
        ("task_open", "task_unverified", "scheduler_pending"), 1), receipt
    assert {root: (_files(root), _bodies(root)) for _, _, root in runs} == before


@pytest.mark.parametrize("channel", CHANNELS)
def test_a_monitor_run_finds_its_link_in_one_probe_among_many_scopes(tmp_path, monkeypatch, channel):
    """主控 12-18 06:1x：local/main 有 137 个工作区，监控运行的链接也要第一次就找到。本地走 TUI 从项目目录启动
    （full-access，代理工作区是项目目录）；飞书户在户墙下（代理工作区是户根）。红（6e015c98b）：没有指针，
    逐个探 137 个工作区超过上界，两轮都留着。"""
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    project = tmp_path / "project"
    project.mkdir()
    runs, conversations = _real_runs(env, project, 2, access_mode="full-access" if channel == "local" else None)
    from agent_py_agent.agent.user_space.runtime_paths import _workspace_scope_id

    scope = conversations.parent.name
    assert scope == _workspace_scope_id(project if channel == "local" else env.root), scope
    for i in range(136):
        (conversations.parent.parent / f"elsewhere{i:03d}-000000000000" / "conversations" / "tasks").mkdir(parents=True)
    assert len(list(conversations.parent.parent.iterdir())) == 137
    # 指针直达链接所在的会话库，别的工作区一个都不看：放在别处的同名未关链接不影响结算。
    for _, run, _ in runs:
        decoy = conversations.parent.parent / "elsewhere000-000000000000" / "conversations" / "tasks" / f"{run}.json"
        link = json.loads((conversations / "tasks" / f"{run}.json").read_text())
        decoy.write_text(json.dumps({**link, "status": "active"}))
    receipt = _maintain(env, now=NOW + timedelta(days=1))
    assert receipt["packed_runs"] == 2 and not any(root.exists() for _, _, root in runs), receipt


@pytest.mark.parametrize("channel", CHANNELS)
def test_a_gateway_run_is_kept_before_any_link_lookup(tmp_path, monkeypatch, channel):
    """主控 12-18 06:1x：网关建的运行（source gateway，task_id 不是运行键，没有链接）本版照旧留散件，原因清楚，
    每页不找链接、不探工作区。红（6e015c98b）：RUNNING 的网关运行也去找链接。"""
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    ((_, _, root),), _ = _real_runs(env, tmp_path, 1)
    identity_path = root / "work" / "run_workspace.json"
    identity = json.loads(identity_path.read_text())
    identity["source"] = "gateway"  # 网关轮次的身份文件只差这一项（task_id 另取，链接不在任何会话库）
    identity_path.write_text(json.dumps(identity, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    def looked_up(*args, **kwargs):
        raise AssertionError("a gateway run asked for its task link")

    # 只换运行目录页找链接库的那一步（任务记录打包也用 _run_task_unsettled，不在这里拦）。
    monkeypatch.setattr(owner_maintenance, "_run_link_store", looked_up)
    before = (_files(root), _bodies(root))
    receipt = _maintain(env, now=NOW + timedelta(days=1))
    assert receipt["packed_runs"] == 0 and receipt["retired"] == 0, receipt
    assert receipt["kept"].get("not_scheduled_run") == 1, receipt
    assert (_files(root), _bodies(root)) == before


@pytest.mark.parametrize("channel", CHANNELS)
def test_a_run_is_settled_only_by_the_store_its_identity_names(tmp_path, monkeypatch, channel):
    """主控 12-18 06:3x：运行只认身份里记的那一个会话库。没记的（本版之前建的运行）、记成绝对路径的、带 .. 出户再
    回来的、不是字符串的，各自计数留着，不去探；记的库里没有这条链接（原件和打包件都没有）的也留着。
    红（6e015c98b）：逐个工作区探到链接，五轮全打包。"""
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    runs, conversations = _real_runs(env, tmp_path, 5)
    relative = conversations.relative_to(env.root).as_posix()
    records = [None, str(conversations), f"../{env.root.name}/{relative}", 7,
               "workspace/runtime/workspaces/elsewhere-000000000000/conversations"]
    for (_, _, root), record in zip(runs, records, strict=True):
        path = root / "work" / "run_workspace.json"
        identity = json.loads(path.read_text())
        if record is None:
            del identity["task_link_store"]
        else:
            identity["task_link_store"] = record
        path.write_text(json.dumps(identity, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    before = {root: (_files(root), _bodies(root)) for _, _, root in runs}
    receipt = _maintain(env, now=NOW + timedelta(days=1))
    assert receipt["packed_runs"] == 0 and receipt["retired"] == 0, receipt
    assert receipt["kept"] == {"task_link_store_unnamed": 1, "task_link_store_invalid": 3, "task_unverified": 1}, receipt
    assert {root: (_files(root), _bodies(root)) for _, _, root in runs} == before


@pytest.mark.parametrize("channel", CHANNELS)
def test_a_tool_run_packs_after_the_tool_output_lane_leaves_its_skeleton(tmp_path, monkeypatch, channel):
    """SA-11（主控 12-18 06:5x）：调过工具的运行，要等本户工具输出留存期（tool_output_days，默认 30 天）满、工具输出
    被收走，才成纯骨架。运行页回看的天数取同一个留存期加宽限，那时这轮还在页里，照样整目录打包。
    红（3e5964612）：只回看 7 天，工具输出收走以后这轮再没被看到，8 份正文和 2 把锁一直留着。"""
    from agent_py_agent.agent.memory_archive.tool_output_retention import (
        OWNER_TOOL_OUTPUT_RETENTION_DAYS,
    )

    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    ((_, _, root),), _ = _real_runs(env, tmp_path, 1)
    outputs = root / "work" / "blobs" / "tool_outputs"
    outputs.mkdir(mode=0o700, parents=True)
    os.chmod(root / "work" / "blobs", 0o700)
    (outputs / "index.jsonl").write_text('{"tool_call_id": "synthetic"}\n')
    first = _maintain(env, now=NOW + timedelta(days=1))
    # 工具输出还在：不是骨架，只退 6 把锁。
    assert first["packed_runs"] == 0 and first["retired"] == 6 and root.exists(), first
    # 留存期满，工具输出 lane 收走正文，留下两层空目录（同 a 的骨架）。
    (outputs / "index.jsonl").unlink()
    later = _maintain(env, now=NOW + timedelta(days=OWNER_TOOL_OUTPUT_RETENTION_DAYS + 2))
    assert later["packed_runs"] == 1 and not root.exists(), later
