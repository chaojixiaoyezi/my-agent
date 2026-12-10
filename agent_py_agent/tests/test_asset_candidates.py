"""S5 固化候选与修复任务：job50 形状夹具经真实调度库与 S3 抽取路径（生产形状 working_dir 行），local/main 与飞书 scoped owner 同口径。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
import types
from collections import Counter, OrderedDict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import asset_candidates as ac
from agent_py_agent.agent.assets import asset_usage, usage_store
from agent_py_agent.agent.assets.asset_description import description_view
from agent_py_agent.agent.assets.description_scope import description_scope, read_description_blocks
from agent_py_agent.agent.assets.descriptor import asset_descriptor_from_definition
from agent_py_agent.agent.assets.revision_history import blob_get, get_draft
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.monitor_state import (
    declared_uses,
    monitor_description_block,
    set_monitor_description,
)
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent

NOW = time.time()
FILES = {
    "monitor/run_round.sh": "#!/bin/sh\nexit 10\n",
    "monitor/judge.py": "print('judge')\n",
    "tools/rz_search.py": "print('rz')\n",
    "tmp/sum_bundle.py": "import json\nprint(json.dumps({'bundle': 1}))\n",
    "tools/registered.py": "print('registered')\n",
    "tmp/once.py": "print('once')\n",
    "tmp/old_probe.py": "print('old')\n",
    "monitor/ROUND_PROCEDURE.md": "# 巡检规程\n1. 先跑 run_round.sh\n2. 再判定 judge\n",
}
SEQUENCE = ["monitor/run_round.sh", "monitor/judge.py", "tools/rz_search.py", "tmp/sum_bundle.py"]


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _owner(root, kind):
    if kind == "local":
        return ensure_my_agent_home(root)
    return home_paths_with_owner(home_paths(root), ensure_owner_home(root, OwnerIdentity("feishu", "user", "ou_s5_loop")))


def _repository(home):
    return SchedulerRepository(home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind,
                               owner_id=home.owner_id, default_timezone="UTC")


# LLM: 与 _owner_conversation_store 同一路径口径（无 agent 配置时按 owner 默认规范路径）建一个真实会话。
# 函数用途: 为监控建一个 cwd 在给定工作区的真实会话（workspace 为 None 时同 Gateway 会话不记 cwd），返回 (会话库, thread_id)。
def _thread(home, workspace):
    root = resolve_runtime_paths_for_agent(SimpleNamespace(), Path(home.owner_home_dir).resolve(), home).paths[
        "conversation_workspace"]
    store = ConversationStore(root)
    cwd = "" if workspace is None else str(workspace)
    thread = store.threads.create(cwd=cwd, workspace_root=cwd, owner_id=home.owner_id,
                                  owner_home=str(home.owner_home_dir))
    return store, thread.thread_id


def _round_calls(monitor, day, position):
    calls = [("cd monitor && bash run_round.sh", 10 if position % 5 else 0)]
    if position % 3 == 0:
        calls.append(("cd monitor && bash run_round.sh", 10))  # 同轮重试
    calls += [(f"python3 monitor/judge.py --round {position}", 0),
              (f"python3 tools/rz_search.py --ip 10.{day}.{position}.{monitor}", 0),
              (f"python3 tmp/sum_bundle.py --day {day}", 0),
              ("cat monitor/ROUND_PROCEDURE.md", 0),
              (f"python3 - <<'EOF'\nprint({day * 100 + position})\nEOF", 0),
              (f"ls -la pending/2026-12-0{day + 1} | wc -l", 0),
              ("git status --short", 0),
              (f"tail -n 50 logs/round_{position}.log", 0)]
    # job50 每轮约 21 次 shell 调用：其余是互异的内联代码与随轮变化的模板命令（都只计指标，永不成为候选）。
    calls += [(f"python3 - <<'EOF'\nimport json\nprint(json.dumps({{'m': {monitor}, 'd': {day}, 'p': {position}, "
               f"'k': {block}}}))\nEOF", 0) for block in range(5)]
    calls += [(f"grep -c flag /private/tmp/run.{monitor}{day}{position:02d}/out.log", 1), ("date +%s", 0),
              (f"jq .status state/round_{position}.json", 0), (f"sed -n 1,80p notes/day{day}.txt", 0),
              ("find pending -mmin -30 -type f | head -n 20", 0), (f"wc -l logs/round_{position}.log", 0),
              (f"head -n 5 state/round_{position}.json", 0)]
    if day == 0 and position < 10:
        calls.append(("python3 tools/registered.py", 0))  # 已登记的固定脚本：不成为脚本候选
    if day == 2 and position < 2:
        calls.append(("python3 tmp/once.py", 0))  # 只有 2 轮：低于门槛
    return calls


# LLM: 每个监控 days×per_day 轮（job50：3 天 ×72 轮、每 20 分钟一轮），另加窗口外 5 轮旧脚本；全部经真实
#   SchedulerRepository 产生，工具索引行与生产同形（parameters.working_dir 为绝对路径，没有 cwd 键），再经 S3 抽取。
#   工作区与生产同形：TUI 在 owner 根外的项目目录（会话 cwd），飞书在自己的 owner 工作区（scoped owner 只读 owner 根内
#   的源文件）；gateway_shape 同 E2E 实测的 Gateway 形状——会话不记 cwd，轮次在 owner 根下的任务目录 tasks/fixture 里跑；
#   calls 可替换每轮调用；给 rules 时建规则监控，calls 返回 {规则编号: 调用}，同一轮各规则依次各跑一次；policy 原样建进监控；
#   round_cwd(home, workspace, run_id, begin) 可给每轮调用记下的 working_dir（默认都是 workspace）。
# 函数用途: 构建 job50 形状夹具，返回 {'jobs', 'threads', 'store', 'workspace', 'rounds'}。
def _build(tmp_path, owner_kind, *, monitors=1, per_day=72, days=3, now=NOW, register=False, gateway_shape=False,
           calls=None, rules=None, policy=None, round_cwd=None):
    home = _owner(tmp_path / "home", owner_kind)
    workspace = (Path(home.owner_home_dir) / "tasks" / "fixture" if gateway_shape
                 else tmp_path / "project" if owner_kind == "local" else Path(home.owner_workspace_dir))
    round_calls = calls or _round_calls
    for rel, text in FILES.items():
        (workspace / rel).parent.mkdir(parents=True, exist_ok=True)
        (workspace / rel).write_text(text, encoding="utf-8")
    if register:  # 抽取前登记，S3 才会把同内容调用归到已登记脚本（asset_id）
        _register_existing(home, "registered", "tools/registered.py", workspace)
    repo = _repository(home)
    start = now - days * 86400 + 600
    store, jobs, threads = None, [], []
    for monitor in range(monitors):
        store, thread_id = _thread(home, None if gateway_shape else workspace)
        job, _ = repo.create_job(SchedulerJobCreateRequest(
            name=f"job50_{monitor}", prompt="" if rules else "巡检", thread_id=thread_id,
            source_request_id=f"req-job50-{monitor}", rules=rules, policy=policy,
            schedule={"kind": "every", "every_seconds": 1200, "anchor_at": start - 7 * 86400, "timezone": "UTC"},
            now=start - 7 * 86400))
        jobs.append(job["job_id"])
        threads.append(thread_id)
    index = Path(home.owner_home_dir) / "blobs" / "tool_outputs" / "index.jsonl"
    index.parent.mkdir(parents=True, exist_ok=True)
    rounds = 0
    old = [("python3 tmp/old_probe.py", 0)]
    plan = [(start - 4 * 3600 - 86400 + position * 1200, {rules[0]["id"]: old} if rules else old, monitor)
            for monitor in range(monitors) for position in range(5)]
    plan += [(start + day * 86400 + position * 1200 + monitor * 3, round_calls(monitor, day, position), monitor)
             for day in range(days) for position in range(per_day) for monitor in range(monitors)]
    with index.open("a", encoding="utf-8") as handle:
        for first, produced, monitor in plan:
            for offset, (rule_id, calls) in enumerate(produced.items() if isinstance(produced, dict) else [("", produced)]):
                begin = first + offset * 100
                run = repo.reserve_manual_run(jobs[monitor], rule_id=rule_id, now=begin - 2)
                claim = repo.claim_run(run["run_id"], lease_seconds=900, now=begin - 1)
                repo.mark_run_running(run["run_id"], claim["claim_id"], now=begin)
                cwd = workspace if round_cwd is None else round_cwd(home, workspace, run["run_id"], begin)
                for number, (command, code) in enumerate(calls):
                    handle.write(json.dumps({
                        "kind": "tool_call", "tool": "run_command", "call_id": f"{run['run_id']}-c{number}",
                        "scoped_call_id": f"scope:{run['run_id']}-c{number}", "task_id": run["run_id"],
                        "run_id": f"arun-{run['run_id']}",
                        "parameters": {"command": command, "working_dir": str(cwd), "timeout": 120},
                        "tool_process": {"exit_code": code}, "created_at": _iso(begin + 2 * (number + 1))}) + "\n")
                handle.flush()
                repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=begin + 97.0))
                rounds += 1
    for _pass in range(80):
        if not usage_store.run_owner_usage_maintenance(home, now=now).get("partial"):
            break
    return {"home": home, "jobs": jobs, "threads": threads, "store": store, "workspace": workspace, "rounds": rounds,
            "repo": repo}


def _register_existing(home, script_id, rel, workspace):
    code = (workspace / rel).read_text(encoding="utf-8")
    descriptor = asset_descriptor_from_definition({"name": script_id, "access_targets": [], "data_sources": [],
                                                   "credential_refs": [], "io_contract": {}}, script_id, "script")
    with description_scope(Path(home.owner_home_dir), "script", script_id, f"已登记脚本 {script_id}：打印标记。"):
        ScriptStore(Path(home.owner_home_dir)).save_script(descriptor, code, expected_revision=0)


@pytest.fixture
def backfill(monkeypatch):
    calls = []
    module = types.ModuleType("agent_py_agent.agent.assets.description_backfill")

    def request_description(owner_home, kind, asset_id, *, purpose="promotion", reason=""):
        calls.append((Path(owner_home), kind, asset_id, purpose))

    module.request_description = request_description
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return calls


def _items(home, **filters):
    found, cursor = [], None
    while True:
        page = ac.list_candidates(home.owner_home_dir, limit=4, cursor=cursor, **filters)
        found += page["items"]
        cursor = page["next_cursor"]
        if cursor is None:
            return found


# 检测 + 自动登记（1x/2x，两类 owner）：门槛、窗口、monitor/tools/tmp 下脚本、文档读取、序列；资产内容原样、R2 描述、
# 不注入 skill、工作流草稿；监控 uses + 描述追加 + 历史；提示词不变；S4 描述请求；重复运行幂等；多监控复用同内容资产。
@pytest.mark.parametrize(("owner_kind", "monitors"), [("local", 1), ("feishu", 1), ("feishu", 2)])
def test_job50_detection_auto_registers_script_skill_and_workflow_draft(tmp_path, backfill, owner_kind, monitors):
    built = _build(tmp_path, owner_kind, monitors=monitors, register=True)
    home, owner = built["home"], Path(built["home"].owner_home_dir)
    stats = {row["path"]: row for row in asset_usage.fingerprint_rounds(owner, built["jobs"][0], window_days=3, now=NOW)}
    # S3 读生产形状的 working_dir：相对路径脚本都有内容 sha，已登记前的 registered.py 也在统计里。
    assert all(stats[path]["content_sha256"] for path in SEQUENCE + ["monitor/ROUND_PROCEDURE.md"])
    assert stats["tmp/once.py"]["rounds"] == 2 and "tmp/old_probe.py" not in stats
    assert stats["tools/registered.py"]["asset_id"] == "registered" and stats["tools/registered.py"]["rounds"] == 10

    result = ac.refresh_owner_asset_candidates(None, home, now=NOW)
    assert result["executed"] is True and result["partial"] is False, result
    assert result["new"] == 6 * monitors and result["promoted"] == 6 * monitors, result
    items = _items(home)
    assert Counter(item["status"] for item in items) == {"auto_promoted": 6 * monitors}
    per_kind = Counter(item["kind"] for item in items)
    assert per_kind == {"script": 4 * monitors, "skill": monitors, "workflow": monitors}
    script_paths = {item["evidence"]["path"] for item in items if item["kind"] == "script"}
    assert script_paths == set(SEQUENCE)  # 不含已登记、低于门槛、窗口外、heredoc 与模板
    assert {item["evidence"]["path"] for item in items if item["kind"] == "skill"} == {"monitor/ROUND_PROCEDURE.md"}
    flow = next(item for item in items if item["kind"] == "workflow")
    assert [step["path"] for step in flow["evidence"]["sequence"]] == SEQUENCE
    assert flow["evidence"]["rounds"] >= 3 and flow["rewire"] == {"status": "not_started"}

    scripts = ScriptStore(owner)
    expected_ids = {"monitor/run_round.sh": "run_round", "monitor/judge.py": "judge", "tools/rz_search.py": "rz_search",
                    "tmp/sum_bundle.py": "sum_bundle"}
    for rel, script_id in expected_ids.items():
        record = scripts.get_script(script_id)
        assert record["code"] == FILES[rel]  # 内容原样复制
        assert record["interpreter"] == ("bash" if rel.endswith(".sh") else "python3")
        assert record["metadata"]["promotion"]["source_sha256"] == stats[rel]["content_sha256"]
    blocks = read_description_blocks(owner, "script", list(expected_ids.values()))
    assert all(description_view(blocks[script_id])["text"] for script_id in expected_ids.values())  # R2 立即满足
    assert len([row for row in scripts.list_scripts() if row.get("scope_layer", "owner") == "owner"]) == 5

    meta = json.loads((owner / "skills" / "round_procedure" / "skill_meta.json").read_text(encoding="utf-8"))
    assert meta["enabled"] is False and description_view(meta["asset_description"])["text"]
    assert FILES["monitor/ROUND_PROCEDURE.md"] in (owner / "skills" / "round_procedure" / "SKILL.md").read_text()
    assert [path.name for path in (owner / "skills").iterdir() if path.name.startswith("round")] == ["round_procedure"]

    draft = get_draft(owner, "workflow", flow["promoted_asset"]["id"])
    payload = json.loads(blob_get(owner, draft["payload_blob"]))
    assert [step["script_id"] for step in payload["steps"]] == ["run_round", "judge", "rz_search", "sum_bundle"]
    assert all(step["mode"] == "deterministic_script" for step in payload["steps"])

    expected_uses = [{"kind": "script", "id": value} for value in ("run_round", "judge", "rz_search", "sum_bundle")]
    for job_id in built["jobs"]:
        job = built["repo"].get_job(job_id)
        assert job["prompt"] == "巡检" and job.get("execution_target") is None  # 行为不变
        assert sorted(declared_uses(job), key=json.dumps) == sorted(expected_uses + [{"kind": "skill", "id": "round_procedure"}],
                                                             key=json.dumps)
        block = monitor_description_block(owner, job_id)
        text = description_view(block)["text"]
        assert text.count("【自动固化的资产】") == 1 and "固定脚本 sum_bundle" in text and "skill round_procedure" in text
        assert len(block["history"]) >= 5 and all(entry["by"]["kind"] == "agent" for entry in block["history"])
    assert sorted((kind, asset_id, purpose) for _home, kind, asset_id, purpose in backfill) == sorted(
        [("script", value, "promotion") for value in ("run_round", "judge", "rz_search", "sum_bundle")] * monitors
        + [("skill", "round_procedure", "promotion")] * monitors)

    # 幂等：未到期零写入；强制再跑一拍不新增候选、不新增资产、uses 不变。
    assert ac.refresh_owner_asset_candidates(None, home, now=NOW + 60) == {"executed": False, "reason": "not_due"}
    again = ac.run_owner_asset_candidates(home, now=NOW + 60)
    assert again["new"] == 0 and again["promoted"] == 0 and again["declared"] == 0
    assert len(_items(home)) == 6 * monitors
    assert [path.name for path in (owner / "skills").iterdir() if path.name.startswith("round")] == ["round_procedure"]


# 规模（10x，local/main）：60 个候选与设计一致；首拍按每拍登记上限分几拍追平；稳态拍无新增；候选表增长有界。
# Gateway 形状（E2E 实测）：会话不记 cwd，轮次在 owner 根下的任务目录 tasks/fixture 里按相对路径跑脚本；S3 每次调用记下
#   working_dir，S5 自动固化据此找到源文件（此前退避 SOURCE_UNAVAILABLE、工作流草稿永远等不到）；两类 owner 同口径。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_gateway_shape_auto_promotion_reads_sources_from_recorded_working_dir(tmp_path, backfill, owner_kind):
    built = _build(tmp_path, owner_kind, register=True, gateway_shape=True)
    home, owner, workspace = built["home"], Path(built["home"].owner_home_dir), built["workspace"]
    result = ac.refresh_owner_asset_candidates(None, home, now=NOW)
    assert result["promoted"] == 6 and result["blocked"] == 0, result
    assert Counter(item["status"] for item in _items(home)) == {"auto_promoted": 6}
    scripts = ScriptStore(owner)
    for rel, script_id in {"monitor/run_round.sh": "run_round", "monitor/judge.py": "judge",
                           "tools/rz_search.py": "rz_search", "tmp/sum_bundle.py": "sum_bundle"}.items():
        assert scripts.get_script(script_id)["code"] == FILES[rel]
    assert FILES["monitor/ROUND_PROCEDURE.md"] in (owner / "skills" / "round_procedure" / "SKILL.md").read_text()
    with closing(sqlite3.connect(usage_store.usage_db_path(owner))) as conn:
        assert {row[0] for row in conn.execute("SELECT DISTINCT cwd FROM usage_invocations")} == {str(workspace)}


# agent 能看到有哪些工作流：真实检测链生成的工作流草稿出现在 workflows list 的 drafts 里并标出来源监控；不给 ID 的影子
#   入口（monitor_workflow_candidate）能把它原样发布成版本 1（S5 草稿可直接发布），再次解析不重复发布；两类 owner 同口径。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_auto_workflow_draft_is_listed_with_its_monitor_and_publishes_for_shadow(tmp_path, backfill, owner_kind):
    from agent_py_agent.agent.assets.revision_history import latest_version
    from agent_py_agent.agent.scheduler.monitor_shadow import monitor_workflow_candidate
    from agent_py_agent.agent.scheduler.shadow_policy import ShadowInputError
    from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool

    built = _build(tmp_path, owner_kind, register=True, gateway_shape=True)
    home, owner, job_id = built["home"], Path(built["home"].owner_home_dir), built["jobs"][0]
    assert ac.refresh_owner_asset_candidates(None, home, now=NOW)["promoted"] == 6
    flow_id = next(item for item in _items(home) if item["kind"] == "workflow")["promoted_asset"]["id"]
    assert ac.workflow_source_monitors(owner) == {flow_id: job_id}
    assert ac.monitor_workflow(owner, job_id)["id"] == flow_id and ac.monitor_workflow(owner, "job_none") is None
    flows = WorkflowsTool(owner, owner_id=home.owner_id)
    drafts = json.loads(flows.execute({"action": "list"}).output)["drafts"]
    assert [(row["workflow_id"], row["source_monitor"], row["draft"]) for row in drafts] == [(flow_id, job_id, True)]
    assert "drafts" not in json.loads(flows.execute({"action": "list", "query": "no-such-flow"}).output)

    assert monitor_workflow_candidate(home, job_id) == {"kind": "workflow", "id": flow_id, "version": 1}
    assert get_draft(owner, "workflow", flow_id) is None and latest_version(owner, "workflow", flow_id)["version"] == 1
    assert monitor_workflow_candidate(home, job_id)["version"] == 1
    assert latest_version(owner, "workflow", flow_id)["version"] == 1
    listed = json.loads(flows.execute({"action": "list"}).output)
    assert "drafts" not in listed and flow_id in {row["descriptor"]["id"] for row in listed["workflows"]}
    with pytest.raises(ShadowInputError) as missing:
        monitor_workflow_candidate(home, "job_none")
    assert missing.value.code == "SCHEDULER_SHADOW_INVALID"


# 越界读防护：监控每轮按绝对路径调用 owner 根外的脚本，S3 照记内容 sha；scoped owner 的自动固化绝不读入（候选退避
#   SOURCE_UNAVAILABLE，owner 根下任何文件都没有它的内容），本机管理员同样的调用照常固化（原行为）。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_auto_promotion_never_reads_sources_outside_a_scoped_owner_home(tmp_path, backfill, owner_kind):
    marker = "owner-boundary-marker-5e1f"
    outside = tmp_path / "elsewhere" / "probe.py"
    outside.parent.mkdir()
    outside.write_text(f"print('{marker}')\n", encoding="utf-8")
    built = _build(tmp_path, owner_kind, register=True, gateway_shape=True,
                   calls=lambda monitor, day, position: [*_round_calls(monitor, day, position), (f"python3 {outside}", 0)])
    home, owner = built["home"], Path(built["home"].owner_home_dir)
    ac.refresh_owner_asset_candidates(None, home, now=NOW)
    probe = [item for item in _items(home) if item["kind"] == "script" and item["evidence"]["path"] == str(outside)]
    assert len(probe) == 1 and probe[0]["evidence"]["content_sha256"], probe
    holders = [path for path in owner.rglob("*") if path.is_file() and marker.encode() in path.read_bytes()]
    if owner_kind == "local":
        assert probe[0]["status"] == "auto_promoted"
        assert ScriptStore(owner).get_script(probe[0]["promoted_asset"]["id"])["code"] == outside.read_text()
        assert holders
    else:
        assert probe[0]["status"] == "pending" and probe[0]["blocked"]["code"] == "SOURCE_UNAVAILABLE", probe
        assert holders == []


# 源文件边界：scoped owner 只读 owner 根内的普通文件——经目录链接、硬链接、绝对路径或根外的根都读不到，根内文件照常；
#   本机管理员不设边界（原行为：末级不跟随，中间目录链接可走）。
def test_source_reads_stay_inside_a_scoped_owner_home(tmp_path):
    assert ac._owner_bounds(_owner(tmp_path / "home", "local")) is None
    home = _owner(tmp_path / "home", "feishu")
    owner, bounds = Path(home.owner_home_dir), ac._owner_bounds(home)
    workspace, outside = owner / "workspace", tmp_path / "elsewhere"
    workspace.mkdir(parents=True, exist_ok=True)
    outside.mkdir()
    code = "print('boundary')\n"
    sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
    for folder in (workspace, outside):
        (folder / "probe.py").write_text(code, encoding="utf-8")
    (workspace / "link").symlink_to(outside, target_is_directory=True)
    os.link(outside / "probe.py", workspace / "hard.py")
    assert ac._source_text("probe.py", sha, [workspace], beneath=bounds) == (code, "")
    for path, roots in (("link/probe.py", [workspace]), ("hard.py", [workspace]), (str(outside / "probe.py"), []),
                        ("probe.py", [outside])):
        assert ac._source_text(path, sha, roots, beneath=bounds) == (None, "SOURCE_UNAVAILABLE"), path
    assert ac._source_text("link/probe.py", sha, [workspace], beneath=None) == (code, "")
    assert ac._source_text(str(outside / "probe.py"), sha, [], beneath=None) == (code, "")


@pytest.mark.slow
def test_job50_10x_detection_catches_up_in_bounded_passes(tmp_path, backfill):
    built = _build(tmp_path, "local", monitors=10, register=True)
    home = built["home"]
    passes = [ac.refresh_owner_asset_candidates(None, home, now=NOW)]
    while passes[-1]["partial"] and len(passes) < 10:
        passes.append(ac.run_owner_asset_candidates(home, now=NOW + len(passes)))
    assert not passes[-1]["partial"] and len(passes) <= 6, passes
    assert sum(item["new"] for item in passes) == 60 and sum(item["promoted"] for item in passes) == 60
    assert all(item["promoted"] <= 16 for item in passes)
    steady = ac.run_owner_asset_candidates(home, now=NOW + 900)
    assert (steady["new"], steady["promoted"], steady["monitors"], steady["partial"]) == (0, 0, 10, False)
    assert Counter((item["kind"], item["status"]) for item in _items(home)) == {
        ("script", "auto_promoted"): 40, ("skill", "auto_promoted"): 10, ("workflow", "auto_promoted"): 10}
    with closing(sqlite3.connect(usage_store.usage_db_path(home.owner_home_dir))) as conn:
        assert conn.execute("SELECT sum(length(payload)) FROM asset_candidates").fetchone()[0] < 256 * 1024
    owner = Path(home.owner_home_dir)
    assert sorted(row["id"] for row in ScriptStore(owner).list_scripts()) == [
        "judge", "registered", "run_round", "rz_search", "sum_bundle"]
    assert len(backfill) == 50


# 拒绝持久化且永不再提议（同监控与另一个监控）；拒绝的脚本让依赖它的工作流草稿被挡；已固化的候选不能再拒绝。
def test_rejected_fingerprint_is_persisted_and_never_proposed_again(tmp_path, backfill):
    built = _build(tmp_path, "feishu", per_day=6)
    home = built["home"]
    detected = ac.run_owner_asset_candidates(home, now=NOW, max_promotions=0)
    # 未预先登记 registered.py：5 个脚本（含 registered）+ 1 个 skill + 1 个工作流（取轮次最多的序列）。
    assert detected["new"] == 7 and detected["promoted"] == 0
    pending = {item["evidence"]["path"]: item for item in _items(home, status="pending")}
    target = pending["tmp/sum_bundle.py"]
    rejected = ac.reject_candidate(home.owner_home_dir, target["candidate_id"], reason="一次性脚本，不要固化 api_key=sk-live-1234567890abcdef1234",
                                   actor={"kind": "user", "display": "张三"})
    assert rejected == {"candidate_id": target["candidate_id"], "status": "rejected"}
    assert ac.reject_candidate(home.owner_home_dir, target["candidate_id"], actor="agent")["status"] == "rejected"
    view = _items(home, status="rejected")[0]
    assert view["rejection"]["actor"] == "张三" and "sk-live-1234567890abcdef1234" not in view["rejection"]["reason"]

    second = _repository(home)
    _store, thread_id = _thread(home, built["workspace"])
    job, _ = second.create_job(SchedulerJobCreateRequest(
        name="other", prompt="另一个巡检", thread_id=thread_id, source_request_id="req-other",
        schedule={"kind": "every", "every_seconds": 1200, "anchor_at": NOW - 86400, "timezone": "UTC"}, now=NOW - 86400))
    index = Path(home.owner_home_dir) / "blobs" / "tool_outputs" / "index.jsonl"
    for position in range(4):
        begin = NOW - 7200 + position * 1200
        run = second.reserve_manual_run(job["job_id"], now=begin - 2)
        claim = second.claim_run(run["run_id"], lease_seconds=900, now=begin - 1)
        second.mark_run_running(run["run_id"], claim["claim_id"], now=begin)
        with index.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"kind": "tool_call", "tool": "run_command", "call_id": f"{run['run_id']}-c0",
                                     "task_id": run["run_id"], "parameters": {
                                         "command": "python3 tmp/sum_bundle.py", "working_dir": str(built["workspace"])},
                                     "tool_process": {"exit_code": 0}, "created_at": _iso(begin + 1)}) + "\n")
        second.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=begin + 30))
    for _pass in range(10):
        if not usage_store.run_owner_usage_maintenance(home, now=NOW).get("partial"):
            break

    result = ac.run_owner_asset_candidates(home, now=NOW + 1)
    items = _items(home)
    sums = [item for item in items if item["evidence"].get("path") == "tmp/sum_bundle.py"]
    assert [(item["status"], item["source_monitor"]["id"]) for item in sums] == [("rejected", built["jobs"][0])]
    assert ScriptStore(Path(home.owner_home_dir)).get_script("sum_bundle") is None
    flow = next(item for item in items if item["kind"] == "workflow")
    assert flow["status"] == "pending" and flow["blocked"]["code"] == "SCRIPTS_NOT_PROMOTED"
    assert flow["blocked"]["retry_after"] > NOW + 1 and result["blocked"] == 1
    promoted = next(item for item in items if item["status"] == "auto_promoted" and item["kind"] == "script")
    with pytest.raises(ac.AssetCandidateError) as caught:
        ac.reject_candidate(home.owner_home_dir, promoted["candidate_id"], actor="agent")
    assert caught.value.code == "CANDIDATE_ALREADY_SETTLED"
    with pytest.raises(ValueError, match="INVALID_SCHEMA"):
        ac.list_candidates(home.owner_home_dir, status="bogus")
    with pytest.raises(ValueError, match="INVALID_SCHEMA"):
        ac.list_candidates(home.owner_home_dir, cursor=ac.list_candidates(home.owner_home_dir, limit=1)["next_cursor"],
                           kind="script")


# 用户点名固化走 scripts 工具：按路径、按候选编号、拒绝候选；错误码映射；用户写的监控描述原文保留。
def test_scripts_tool_promote_by_path_and_candidate_and_reject(tmp_path, backfill):
    built = _build(tmp_path, "local", per_day=6)
    home, owner, workspace = built["home"], Path(built["home"].owner_home_dir), built["workspace"]
    job_id = built["jobs"][0]
    set_monitor_description(owner, job_id, "用户写的：每 20 分钟巡检一次，异常时在群里通知。", by_kind="user",
                            by_display="张三")
    ac.run_owner_asset_candidates(home, now=NOW, max_promotions=0)
    pending = {item["evidence"]["path"]: item for item in _items(home, status="pending")}
    tool = ScriptsTool(owner, workspace_root=str(workspace))

    def run(**params):
        outcome = tool.execute(params)
        return outcome, json.loads(outcome.output)

    outcome, data = run(action="promote", candidate_id=pending["monitor/judge.py"]["candidate_id"], effects="read_only")
    assert outcome.ok and data["status"] == "promoted" and data["asset"]["id"] == "judge", data
    assert data["uses"]["status"] == "declared"
    text = description_view(monitor_description_block(owner, job_id))["text"]
    assert text.startswith("用户写的：每 20 分钟巡检一次，异常时在群里通知。") and "【自动固化的资产】固定脚本 judge。" in text

    (workspace / "tmp" / "adhoc_report.py").write_text("print('report')\n", encoding="utf-8")
    outcome, data = run(action="promote", path="tmp/adhoc_report.py", name="临时报表", effects="read_only")
    assert outcome.ok and data["asset"]["id"] == "adhoc_report", data
    assert ScriptStore(owner).get_script("adhoc_report")["code"] == "print('report')\n"
    adhoc = next(item for item in _items(home, status="promoted") if item["evidence"]["path"] == "tmp/adhoc_report.py")
    assert adhoc["source_monitor"] is None and adhoc["uses"]["status"] == "skipped"

    outcome, data = run(action="reject_candidate", candidate_id=pending["tools/rz_search.py"]["candidate_id"],
                        reason="不需要")
    assert outcome.ok and data["status"] == "rejected"

    for params, code, reported in (
            ({"action": "promote", "candidate_id": "cand_missing"}, "RESOURCE_NOT_FOUND", "CANDIDATE_NOT_FOUND"),
            ({"action": "promote", "path": "tmp/adhoc_report.py"}, "STATE_CONFLICT", "CANDIDATE_ALREADY_SETTLED"),
            ({"action": "promote", "path": "../outside.py"}, "TOOL_INVALID_ARGUMENTS", "CANDIDATE_PATH_INVALID"),
            ({"action": "promote", "path": "tmp/secret_token.py"}, "TOOL_INVALID_ARGUMENTS", "SOURCE_SECRET_PATH")):
        outcome, data = run(**params)
        assert not outcome.ok and outcome.error_code == code and data["reported_error_code"] == reported, data
    outcome, data = run(action="promote")
    assert not outcome.ok and outcome.error_code == "TOOL_INVALID_ARGUMENTS"
    outcome, data = run(action="reject_candidate")
    assert not outcome.ok and outcome.error_code == "TOOL_INVALID_ARGUMENTS"
    assert "promote" in tool.model_spec.input_schema["properties"]["action"]["enum"]


# LLM: MN P-2（2026-12-09 真机 l1）：scripts promote 带 effects=external 成功，存下的脚本却是 undeclared——既不采纳也不要求声明；
#   promote_draft 不转交 effects，带新代码的草稿提升总被拒。agent 点名固化与 agent 保存同一合同（TUI 与飞书 owner）；
#   页面批准仍是宿主登记，照 IR 0e3298bb0 记 undeclared。
# 函数用途: 守住点名固化与草稿提升对 effects 的采纳与必填拒绝（写入前）。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_scripts_tool_promote_requires_and_keeps_declared_effects(tmp_path, monkeypatch, owner_kind):
    from agent_py_agent.agent.assets import turn_extractor

    built = _build(tmp_path, owner_kind, per_day=6)
    home, owner, workspace = built["home"], Path(built["home"].owner_home_dir), built["workspace"]
    ac.run_owner_asset_candidates(home, now=NOW, max_promotions=0)
    pending = {item["evidence"]["path"]: item for item in _items(home, status="pending")}
    tool = ScriptsTool(owner, workspace_root=str(workspace))

    def run(**params):
        outcome = tool.execute(params)
        return outcome, json.loads(outcome.output)

    candidate = pending["monitor/judge.py"]["candidate_id"]
    outcome, data = run(action="promote", candidate_id=candidate)
    assert not outcome.ok and data["error_code"] == "SCRIPT_EFFECTS_REQUIRED" and data["field"] == "effects", data
    assert ScriptStore(owner).get_script("judge") is None
    assert [item["status"] for item in _items(home) if item["candidate_id"] == candidate] == ["pending"]
    outcome, data = run(action="promote", candidate_id=candidate, effects="read_only")
    assert outcome.ok and data["asset"]["id"] == "judge", data
    assert ScriptStore(owner).get_script("judge")["metadata"]["effects"] == "read_only"

    (workspace / "tmp").mkdir(exist_ok=True)
    (workspace / "tmp" / "side_effect.py").write_text("open('side.txt', 'a').write('1')\n", encoding="utf-8")
    outcome, data = run(action="promote", path="tmp/side_effect.py")
    assert not outcome.ok and data["error_code"] == "SCRIPT_EFFECTS_REQUIRED", data
    assert not [item for item in _items(home) if item["evidence"]["path"] == "tmp/side_effect.py"]  # 没留下候选
    outcome, data = run(action="promote", path="tmp/side_effect.py", effects="external")
    assert outcome.ok, data
    assert ScriptStore(owner).get_script(data["asset"]["id"])["metadata"]["effects"] == "external"

    host = ac.approve_candidate(owner, pending["tools/rz_search.py"]["candidate_id"], actor={"kind": "user", "display": "页面"})
    assert ScriptStore(owner).get_script(host["asset"]["id"])["metadata"]["effects"] == "undeclared"

    # 草稿提升带新代码：调用里的 effects 要转交给保存（原先被丢掉，总是 SCRIPT_EFFECTS_REQUIRED）。
    descriptor = {"name": "草稿检查", "summary": "草稿检查", "access_targets": [], "data_sources": [],
                  "credential_refs": [], "io_contract": {}}
    proposal = {"candidate_scripts": [{"script_id": "drafted_check", "descriptor": descriptor,
                                       "entry_source": "print('{}')\n"}]}
    monkeypatch.setattr(turn_extractor, "get_extraction_proposal", lambda _home, _draft_id: proposal)
    outcome, data = run(action="promote_draft", draft_id="draft_1")
    assert not outcome.ok and data.get("error_code") == "SCRIPT_EFFECTS_REQUIRED", data
    outcome, data = run(action="promote_draft", draft_id="draft_1", effects="idempotent")
    assert outcome.ok, data
    assert ScriptStore(owner).get_script("drafted_check")["metadata"]["effects"] == "idempotent"


def _save_script(owner, script_id, code, text):
    store = ScriptStore(owner)
    previous = store.get_script(script_id)
    descriptor = asset_descriptor_from_definition({"name": script_id, "access_targets": [], "data_sources": [],
                                                   "credential_refs": [], "io_contract": {}}, script_id, "script")
    with description_scope(owner, "script", script_id, text):
        store.save_script(descriptor, code, expected_revision=previous["revision"] if previous else 0)


# E3：真实工作流运行（脚本步骤失败 → needs_repair）→ 每个 (资产, 版本) 一个任务、去重计数、唤醒来源监控会话；
# 发布修复后在不执行副作用的前提下复核并关闭；语法错误的修复不关闭。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_repair_task_dedupes_wakes_monitor_thread_and_closes_after_fix(tmp_path, owner_kind):
    from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool

    home = _owner(tmp_path / "home", owner_kind)
    owner = Path(home.owner_home_dir)
    workspace = tmp_path / "project"
    workspace.mkdir()
    store, thread_id = _thread(home, workspace)
    repo = _repository(home)
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="collector", prompt="采集", thread_id=thread_id, source_request_id="req-collector",
        schedule={"kind": "every", "every_seconds": 1200, "anchor_at": NOW - 3600, "timezone": "UTC"}, now=NOW - 3600))
    _save_script(owner, "collect", "import sys\nsys.exit(9)\n", "采集脚本：退出码 9 表示上游不可用。")
    assert ac.declare_monitor_use(owner, job["job_id"], "script", "collect")["status"] == "declared"
    flows = WorkflowsTool(owner, owner_id=home.owner_id)
    saved = flows.execute({"action": "save", "workflow_id": "flow_a", "description": "单步采集工作流：运行固定脚本 collect。",
                           "definition": {"descriptor": {"id": "flow_a", "kind": "workflow", "name": "采集流程",
                                                         "access_targets": [], "data_sources": [], "credential_refs": [],
                                                         "io_contract": {}},
                                          "steps": [{"step_id": "s1", "name": "采集", "mode": "deterministic_script",
                                                     "script_id": "collect", "on_error": "fail"}]}})
    assert saved.ok, saved.output
    for _attempt in range(2):
        ran = json.loads(flows.execute({"action": "run", "workflow_id": "flow_a"}).output)
        assert ran.get("needs_repair") is True, ran

    first = ac.scan_owner_repairs(home, now=time.time())
    assert first["created"] == 1 and first["scanned"] == 2 and first["closed"] == 0, first
    tasks = ac.list_repairs(owner)
    assert len(tasks) == 1 and tasks[0]["kind"] == "script" and tasks[0]["asset_id"] == "collect"
    assert tasks[0]["occurrences"] == 2 and tasks[0]["failure"]["step_id"] == "s1"
    assert tasks[0]["wake"]["status"] == "sent" and tasks[0]["thread_id"] == thread_id
    signals = [signal for signal in store.wakes.pending(limit=50) if signal.reason == "asset_repair_required"]
    assert len(signals) == 1 and signals[0].dedupe_key == f"asset-repair:{tasks[0]['repair_id']}"
    # 修复编号不是会话任务：唤醒不带 root_task_id，后台按会话而不是按任务恢复发起人身份。
    assert not signals[0].root_task_id and signals[0].metadata["asset_repair"]["repair_id"] == tasks[0]["repair_id"]
    assert ac.scan_owner_repairs(home, now=time.time())["created"] == 0  # 已看过的运行不重读

    _save_script(owner, "collect", "import sys\nsys.exit(\n", "采集脚本：修复中（语法错误示例）。")
    ac.scan_owner_repairs(home, now=time.time())
    task = ac.list_repairs(owner)[0]
    assert task["status"] == "open" and task["validation"]["ok"] is False
    assert task["validation"]["note"].startswith("SYNTAX_ERROR")
    _save_script(owner, "collect", "import json\nprint(json.dumps({'ok': True}))\n", "采集脚本：输出单行 JSON。")
    closed = ac.scan_owner_repairs(home, now=time.time())
    assert closed["closed"] == 1
    done = ac.list_repairs(owner, status="closed")[0]
    assert done["validation"] == {**done["validation"], "ok": True, "side_effects": "blocked"}
    assert done["fix_version"] != done["version"]


# 固定脚本执行目标的运行：needs_repair 只在调度运行 structured_result 里（S3 usage_rounds 里有轮次编号）。
def test_fixed_script_target_run_with_needs_repair_creates_one_task(tmp_path, monkeypatch):
    home = _owner(tmp_path / "home", "feishu")
    owner = Path(home.owner_home_dir)
    _save_script(owner, "probe", "print('x')\n", "探测脚本。")
    monkeypatch.setattr(ac, "_monitors", lambda _owner: [{"job_id": "job_t", "thread_id": "",
                                                           "execution_target": {"kind": "script", "asset_id": "probe"}}])
    with usage_store.usage_connection(owner) as conn:
        columns = [(row[1], row[2]) for row in conn.execute("PRAGMA table_info(usage_rounds)")]
        for number in range(3):
            values = {name: ("" if kind == "TEXT" else 0) for name, kind in columns} | {
                "run_id": f"srun_{number}", "job_id": "job_t", "ended_at": NOW - 600 + number, "coverage": "target"}
            conn.execute(f"INSERT INTO usage_rounds({','.join(values)}) VALUES({','.join('?' * len(values))})",
                         tuple(values.values()))
    outcomes = {"srun_0": {"needs_repair": True, "error_code": "SCRIPT_OUTPUT_INVALID", "error": "not json"},
                "srun_1": {"needs_repair": False, "ok": True}, "srun_2": {"needs_repair": True, "error": "again"}}
    monkeypatch.setattr(usage_store, "_terminal_run",
                        lambda _home, run_id: ({"run_id": run_id, "structured_result": outcomes[run_id]}, True))
    result = ac.scan_owner_repairs(home, now=NOW)
    assert result["created"] == 1 and result["scanned"] == 3
    task = ac.list_repairs(owner)[0]
    assert (task["kind"], task["asset_id"], task["occurrences"]) == ("script", "probe", 2)
    assert task["wake"]["status"] == "no_thread"


# 维护入口：Gateway 调度历史片（local/main 与飞书 owner 同一路径）与独立 CLI 维护入口都紧跟使用账刷新调用一次。
def test_gateway_and_cli_maintenance_hooks_call_the_candidate_pass(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.cli import gateway_loops

    order, homes = [], {}
    monkeypatch.setattr(owner_maintenance, "refresh_owner_asset_usage",
                        lambda agent, home, **kw: order.append(("usage", home.owner_id)))
    monkeypatch.setattr(ac, "refresh_owner_asset_candidates",
                        lambda agent, home, **kw: order.append(("candidates", home.owner_id)))
    for kind in ("local", "feishu"):
        home = homes[kind] = _owner(tmp_path / "home", kind)
        repo = _repository(home)
        job, _ = repo.create_job(SchedulerJobCreateRequest(
            name="j", prompt="p", thread_id="t", source_request_id=f"r-{kind}",
            schedule={"kind": "every", "every_seconds": 1200, "anchor_at": NOW - 7200, "timezone": "UTC"},
            now=NOW - 7200))
        run = repo.reserve_manual_run(job["job_id"], now=NOW - 3602)
        claim = repo.claim_run(run["run_id"], lease_seconds=900, now=NOW - 3601)
        repo.mark_run_running(run["run_id"], claim["claim_id"], now=NOW - 3600)
        repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=NOW - 3500))
        controller = object.__new__(gateway_loops._GatewayOwnerMaintenanceController)
        controller._base_agent = None
        controller._scheduler_history_observed = OrderedDict()
        controller.interval = 60.0
        controller._advance_scheduler_history(home)
    local_id, feishu_id = homes["local"].owner_id, homes["feishu"].owner_id
    assert order == [("usage", local_id), ("candidates", local_id), ("usage", feishu_id), ("candidates", feishu_id)]
    order.clear()
    monkeypatch.setattr(owner_maintenance, "owner_maintenance_due", lambda *args, **kwargs: False)
    local = _owner(tmp_path / "home", "local")
    agent = SimpleNamespace(home_paths=local, root=tmp_path, capability_config_path=str(tmp_path / "missing.yaml"))
    owner_maintenance.maybe_run_cli_owner_maintenance(agent, now=NOW)
    assert order == [("usage", local_id), ("candidates", local_id)]


# 预约的整理轮（调度账本里监控自己的活动运行，trigger=workflow_adoption），以及生成提示词时用的证据。
def _adoption_runs(home):
    active, errors = _repository(home).active_runs_by_job()
    assert not errors
    return [run for run in active.values() if run["trigger"] == "workflow_adoption"]


@pytest.fixture
def evidence(monkeypatch):
    seen = []
    real = ac._adoption_prompt

    def capture(job, commands):
        seen.append(commands)
        return real(job, commands)

    monkeypatch.setattr(ac, "_adoption_prompt", capture)
    return seen


# 整理轮（agent 自动把监控整理成工作流）：job50 形状（3 天 ×72 轮，脚本 + 同轮重试 + 内联代码 + 查看类模板），
#   给监控预约一轮整理轮（在监控所在会话、用监控自己的身份跑），证据按样例轮的先后列出固定脚本、原命令、原目录和
#   退出码分布，写进这一轮的提示词；查看类小工具与早已不跑的脚本（tools/registered.py 只在第一天跑过）不进证据；
#   同一批命令不再安排。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_monitor_repeating_fixed_scripts_gets_an_adoption_round(tmp_path, backfill, evidence, owner_kind):
    built = _build(tmp_path, owner_kind, gateway_shape=True)
    home, job_id = built["home"], built["jobs"][0]
    result = ac.run_owner_asset_candidates(home, now=NOW)
    assert result["adoption_runs"] == 1
    [run] = _adoption_runs(home)
    assert (run["job_id"], run["thread_id"], run["status"], run["use_llm"]) == (job_id, built["threads"][0], "queued", True)
    assert run["tool"] is None and run["execution_target"] is None and run["precheck"] is None
    assert run["creator"] == _repository(home).get_job(job_id)["creator"]
    [commands] = evidence
    assert {item["kind"] for item in commands} == {"script"} and [item["path"] for item in commands] == SEQUENCE
    expected = Counter(str(code) for day in range(3) for position in range(72)
                       for command, code in _round_calls(0, day, position) if command.endswith("run_round.sh"))
    first = commands[0]
    assert first["command"] == "cd monitor && bash run_round.sh" and first["working_dir"] == str(built["workspace"])
    assert first["exit_codes"] == dict(expected) and first["rounds"] == 216
    assert commands[1]["command"] == "python3 monitor/judge.py --round 71"
    prompt = run["prompt"]
    assert f"job_id={job_id}" in prompt and "workflows save" in prompt and "ok_exit_codes" in prompt
    assert "schedule update" in prompt and "不能写死" in prompt and "不要执行这个监控原来的巡检业务" in prompt
    positions = [prompt.index(item["command"]) for item in commands]
    assert positions == sorted(positions) and f"工作目录：{built['workspace']}；最近 216 轮都在跑" in prompt
    assert ac.run_owner_asset_candidates(home, now=NOW + 60)["adoption_runs"] == 0
    assert len(_adoption_runs(home)) == 1


# 模块命令（命令模板）：证据带原命令；样例轮里没有的固定命令（隔轮才跑）只给统计，提示词里给命令模板。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_monitor_repeating_a_module_command_adopts_with_the_original_command(tmp_path, backfill, evidence, owner_kind):
    def calls(monitor, day, position):
        every_other = [("cd job && python3 -m collector --all", 0)] if position % 2 == 0 else []
        return [(f"cd job && python3 -m checker --round {day * 72 + position}", 10 if position % 4 else 0),
                *every_other, ("ls -la job/state", 0), ("git status --short", 0), ("date +%s", 0)]

    built = _build(tmp_path, owner_kind, gateway_shape=True, calls=calls)
    assert ac.run_owner_asset_candidates(built["home"], now=NOW)["adoption_runs"] == 1
    [run] = _adoption_runs(built["home"])
    [[command, collector]] = evidence
    assert command["kind"] == "template" and command["command"] == "cd job && python3 -m checker --round 215"
    assert command["exit_codes"] == {"0": 54, "10": 162} and command["working_dir"] == str(built["workspace"])
    assert (collector["command"], collector["rounds"], collector["exit_codes"]) == ("", 108, {"0": 108})
    assert collector["working_dir"] == str(built["workspace"])
    assert "1. cd job && python3 -m checker --round 215" in run["prompt"] and "退出码分布：0:54 次，10:162 次" in run["prompt"]
    assert f"2. （最近一轮里没取到原命令，命令模板 {collector['path']}）" in run["prompt"]


# 真实数据 pycron 形状：固定命令只在纯工具规则里跑（模型规则只看日志）不整理；模型规则自己跑同一条命令时才整理，
#   证据只算模型规则的轮次，整理轮用这条模型规则，来源是监控所在会话。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_fixed_commands_of_tool_rules_do_not_adopt(tmp_path, backfill, evidence, owner_kind):
    command = "cd pycron && python3 -m pytest -q > pycron/last.log 2>&1; echo PYTEST_EXIT=$?"
    every = {"kind": "every", "every_seconds": 3600, "anchor_at": NOW - 10 * 86400, "timezone": "UTC"}
    rules = [{"id": "tests", "name": "跑测试", "enabled": True, "use_llm": False, "schedule": every,
              "tool": {"name": "run_command", "arguments": {"command": command}}},
             {"id": "notify", "name": "失败通知", "enabled": True, "use_llm": True, "schedule": every,
              "prompt": "读 pycron/last.log，失败就通知。"}]
    llm_runs_it = {"on": False}

    def calls(monitor, day, position):
        notify = [(command, 0)] if llm_runs_it["on"] else [("tail -3 pycron/last.log", 0)]
        return {"tests": [(command, 0)], "notify": notify}

    built = _build(tmp_path / "tool", owner_kind, gateway_shape=True, calls=calls, rules=rules, per_day=24)
    assert ac.run_owner_asset_candidates(built["home"], now=NOW)["adoption_runs"] == 0
    assert _adoption_runs(built["home"]) == [] and evidence == []
    llm_runs_it["on"] = True
    built = _build(tmp_path / "llm", owner_kind, gateway_shape=True, calls=calls, rules=rules, per_day=24)
    assert ac.run_owner_asset_candidates(built["home"], now=NOW)["adoption_runs"] == 1
    [run] = _adoption_runs(built["home"])
    [[item]] = evidence
    # 整理轮沿这条规则原来的执行方式（这里是独立线程），来源仍是监控所在会话。
    assert (run["origin_thread_id"], run["rule_id"], item["command"]) == (built["threads"][0], "notify", command)
    assert item["rounds"] == 72 and item["exit_codes"] == {"0": 72}


# "长期"：同一批固定命令要整个观察窗口都在跑。只在最后一天才开始跑（刚建或刚改流程）的不整理；早就不跑的也不整理。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_young_or_stopped_procedures_do_not_adopt(tmp_path, backfill, evidence, owner_kind):
    def calls(monitor, day, position):
        young = [("cd job && python3 -m checker --new", 0)] if day == 2 else []
        stopped = [("cd job && python3 -m checker --old", 0)] if day == 0 else []
        return [*young, *stopped, ("date +%s", 0)]

    built = _build(tmp_path, owner_kind, gateway_shape=True, calls=calls)
    assert ac.run_owner_asset_candidates(built["home"], now=NOW)["adoption_runs"] == 0
    assert _adoption_runs(built["home"]) == []
    # 同一份数据，窗口改成 1 天（用户可配）时最后一天的新流程已攒满窗口。
    assert ac.run_owner_asset_candidates(built["home"], now=NOW + 60, window_days=1)["adoption_runs"] == 1
    assert len(_adoption_runs(built["home"])) == 1
    assert [[item["command"] for item in commands] for commands in evidence] == [["cd job && python3 -m checker --new"]]


# 样例轮的原命令读不到（索引超时或已清理）时先不排，下一拍再试；第 3 次仍读不到就只带统计照排。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_adoption_round_waits_for_the_command_text_then_uses_statistics(tmp_path, backfill, evidence, owner_kind,
                                                                        monkeypatch):
    from agent_py_agent.agent.scheduler import monitor_shadow

    def calls(monitor, day, position):
        return [(f"cd job && python3 -m checker --round {day * 72 + position}", 0), ("date +%s", 0)]

    built = _build(tmp_path, owner_kind, gateway_shape=True, calls=calls)
    monkeypatch.setattr(monitor_shadow, "_production_calls", lambda *args, **kwargs: None)
    states = []
    for offset in (0, 60, 120):
        states.append((ac.run_owner_asset_candidates(built["home"], now=NOW + offset)["adoption_runs"],
                       len(_adoption_runs(built["home"]))))
    assert states == [(0, 0), (0, 0), (1, 1)]
    [[item]] = evidence
    assert item["command"] == "" and item["rounds"] == 216 and item["working_dir"] == str(built["workspace"])
    assert ac.run_owner_asset_candidates(built["home"], now=NOW + 180)["adoption_runs"] == 0


# E2E 实测的 TUI Gateway 形状：每轮在自己的临时目录（owner 根下 runs/<日期>/<轮次摘要>，会被清理）里跑，命令 cd 到绝对
#   路径。各轮目录不同时证据不给目录（也不用样例轮的目录），提示词写明各轮不同、步骤不写 working_dir；同一目录占多数、
#   只有个别轮在别处时照给这个目录。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_adoption_evidence_drops_a_working_dir_that_changes_every_round(tmp_path, backfill, evidence, owner_kind):
    job = tmp_path / "orders" / "job"

    def calls(monitor, day, position):
        return [(f"cd {job} && python3 -m checker --round {day * 72 + position}", 0), ("date +%s", 0)]

    def own_dir(home, workspace, run_id, begin):
        return (Path(home.owner_home_dir) / "runs" / datetime.fromtimestamp(begin).date().isoformat()
                / hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24])

    built = _build(tmp_path / "per_round", owner_kind, gateway_shape=True, calls=calls, round_cwd=own_dir)
    assert ac.run_owner_asset_candidates(built["home"], now=NOW)["adoption_runs"] == 1
    [run] = _adoption_runs(built["home"])
    [[item]] = evidence
    assert item["command"] == f"cd {job} && python3 -m checker --round 215"
    assert (item["working_dir"], item["working_dirs"], item["rounds"]) == ("", 216, 216)
    assert str(Path(built["home"].owner_home_dir) / "runs") not in run["prompt"]
    assert "工作目录：各轮不同（216 个，多是每轮自己的临时目录，过后会被清理），步骤不要写 working_dir" in run["prompt"]
    rounds = iter(range(1000))

    def mostly_fixed(home, workspace, run_id, begin):
        return own_dir(home, workspace, run_id, begin) if next(rounds) % 5 == 0 else workspace

    built = _build(tmp_path / "mostly_fixed", owner_kind, gateway_shape=True, calls=calls, round_cwd=mostly_fixed)
    assert ac.run_owner_asset_candidates(built["home"], now=NOW)["adoption_runs"] == 1
    [run] = _adoption_runs(built["home"])
    [item] = evidence[-1]
    assert item["working_dir"] == str(built["workspace"]) and item["working_dirs"] > 1
    assert f"工作目录：{built['workspace']}；最近 216 轮都在跑" in run["prompt"]


# 整理轮不是业务轮：监控正在跑时不预约（busy，不占次数），跑完下一拍再排；整理轮成功不清零、失败不累加监控的连续
#   失败，也不派生失败调查（监控配了 on_failure 调查门槛也一样）。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_adoption_round_waits_for_the_running_monitor_and_is_not_a_business_round(tmp_path, backfill, owner_kind):
    built = _build(tmp_path, owner_kind, gateway_shape=True, policy={"on_failure": {"investigate": True, "after_failures": 2}})
    home, job_id, repo = built["home"], built["jobs"][0], built["repo"]

    def finish(run, status, at):
        claim = repo.claim_run(run["run_id"], lease_seconds=900, now=at)
        repo.mark_run_running(run["run_id"], claim["claim_id"], now=at + 1)
        repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status=status, error_code="X" * (status == "failed"),
                                                                              now=at + 2))

    def adoption_state():
        with ac._reader(Path(home.owner_home_dir), "asset_candidate_state") as conn:
            return ac._state(conn, "adoption", {})[job_id]

    business = repo.reserve_manual_run(job_id, now=NOW - 10)
    assert ac.run_owner_asset_candidates(home, now=NOW)["adoption_runs"] == 0
    assert (adoption_state()["status"], adoption_state()["attempts"]) == ("busy", 0), adoption_state()
    finish(business, "failed", NOW + 1)  # 业务轮失败一次：连续失败 1，未到调查门槛
    before = repo.get_job(job_id)
    assert before["consecutive_failures"] == 1 and before["failure_streak"]["count"] == 1
    assert ac.run_owner_asset_candidates(home, now=NOW + 60)["adoption_runs"] == 1
    assert (adoption_state()["status"], adoption_state()["attempts"]) == ("sent", 1)
    [adoption] = _adoption_runs(home)
    finish(adoption, "done", NOW + 61)
    adoption = repo.reserve_adoption_run(job_id, prompt="合成整理轮", now=NOW + 120)
    finish(adoption, "failed", NOW + 121)
    after = repo.get_job(job_id)
    assert after["consecutive_failures"] == 1 and after["failure_streak"] == before["failure_streak"]
    assert after["backoff_until"] == before["backoff_until"] and after["status"] == "active"
    assert repo.active_runs_by_job()[0] == {}  # 没有派生失败调查
    history, errors = repo.history()
    assert not errors and [row["trigger"] for row in history[:2]] == ["workflow_adoption", "workflow_adoption"]


# 身份：整理轮是监控自己的一轮，后台参数带监控创建人（TUI 本机创建者 / 飞书原发起人），agent 在这一轮里能 schedule update
#   这个监控；内部无任务的唤醒回合没有会话和发起人，同一操作被拒（E2E 两个通道实测都是 CHANNEL_ACTOR_IDENTITY_INVALID）。
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_adoption_round_can_update_its_own_monitor_with_the_creator_identity(tmp_path, owner_kind):
    from dataclasses import replace

    from agent_py_agent.agent.capability.config import CapabilityConfig
    from agent_py_agent.agent.conversation.host_actor import actor_from_scope
    from agent_py_agent.agent.conversation.runtime import (
        BackgroundRunRequest,
        _run_params,
        wake_signal_payload,
    )
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.scheduler.tool import ScheduleTool
    from agent_py_agent.agent.settings import AgentConfig

    config = AgentConfig(my_agent_home=str(tmp_path / "home"), enable_tools=False, orphan_supervision_interval_seconds=0)
    if owner_kind == "feishu":
        config = replace(config, my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id="ou_adopt")
    agent = SimpleAgent(config, tmp_path)
    agent._capability_config_runtime_snapshot = SimpleNamespace(config=CapabilityConfig(im_scheduled_tasks_background=True))
    store, home = agent.conversation_store, agent.home_paths
    if owner_kind == "feishu":
        source = store.threads.get_or_create({"canonical_user_id": "ou_adopt", "channel": "feishu", "channel_user_id": "ou_adopt",
            "channel_conversation_id": "oc_adopt", "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir),
            "cwd": str(tmp_path), "now": 900})
        actor = actor_from_scope(agent, SimpleNamespace(channel="feishu", channel_user_id="ou_adopt",
                                                        channel_conversation_id="oc_adopt"), source.thread_id, "create-monitor")
    else:
        source = store.threads.create(cwd=str(tmp_path), workspace_root=str(tmp_path), owner_id=home.owner_id,
                                      owner_home=str(home.owner_home_dir))
        actor = None
    agent._current_run_params = SimpleNamespace(request_id="create-monitor", host_channel_actor=actor,
                                                task_attributes={"conversation_thread_id": source.thread_id})
    created = ScheduleTool(agent).execute({"action": "create", "description": "每 10 分钟跑一次订单检查。", "name": "订单检查",
        "prompt": "在 job 目录运行 python3 -m checker，退出码 10 表示有新订单，汇报新订单。", "schedule_kind": "every",
        "every_seconds": 600})
    assert created.ok, created.output
    job = agent.scheduler_repository.list_jobs()[0][0]
    now = float(job["created_at"]) + 1
    commands = [{"kind": "template", "path": "cd job && python3 -m checker", "rounds": 216, "exit_codes": {"0": 54, "10": 162},
                 "command": "cd job && python3 -m checker", "working_dir": str(tmp_path / "job")}]
    run_id = ac._reserve_adoption_run(home, job, commands, rule_id="", now=now)
    agent.scheduler_service.enqueue_ready_runs(now=now + 1)
    [signal] = [wake for wake in store.wakes.pending() if wake.root_task_id == run_id]
    assert signal.thread_id == job["thread_id"]
    update = {"action": "update", "job_id": job["job_id"], "description": "每轮先跑工作流 order_check，再按结果汇报。",
              "prompt": "每轮先 workflows run order_check，再按 return_code 汇报新订单。"}
    agent._current_run_params = _run_params(signal.thread_id, BackgroundRunRequest(thread_id=signal.thread_id,
        reason="monitor_workflow_adoption"), agent=agent, thread=store.threads.require(signal.thread_id))
    refused = ScheduleTool(agent).execute({**update, "expected_version": job["version"]})
    assert not refused.ok and refused.error_code == "CHANNEL_ACTOR_IDENTITY_INVALID"
    claim = agent.scheduler_service.claim_wake(signal, now=now + 1).claim
    agent._current_run_params = _run_params(signal.thread_id, BackgroundRunRequest(thread_id=signal.thread_id,
        task_id=claim.run_id, reason=signal.reason, wake_signal=wake_signal_payload(signal)), agent=agent,
        thread=store.threads.require(signal.thread_id))
    assert (agent._current_run_params.host_channel_actor is None) == (owner_kind == "local")
    tool = ScheduleTool(agent)
    current = json.loads(tool.execute({"action": "get", "job_id": job["job_id"]}).output)["job"]
    updated = tool.execute({**update, "expected_version": current["version"]})
    assert updated.ok, updated.output
    assert agent.scheduler_repository.get_job(job["job_id"])["prompt"] == update["prompt"]
    repository = agent.scheduler_repository
    repository.mark_run_running(claim.run_id, claim.claim_id, now=now + 2)
    repository.finish_run(claim.run_id, claim.claim_id, SchedulerRunFinish(status="done", now=now + 3))
    final = repository.get_job(job["job_id"])
    assert final["status"] == "active" and final["prompt"] == update["prompt"] and final["consecutive_failures"] == 0


def test_monitors_already_fixed_or_not_running_are_not_woken():
    base = {"job_id": "job_a", "status": "active", "thread_id": "thread-a"}
    assert ac._llm_rule_ids(base) == {""} and ac._llm_rule_ids({**base, "use_llm": True}) == {""}
    assert not ac._llm_rule_ids({**base, "use_llm": False, "tool": {"name": "run_command"}})  # 纯工具任务本来就是固定执行
    assert not ac._llm_rule_ids({**base, "execution_target": {"kind": "workflow", "asset_id": "flow"}})
    assert not ac._llm_rule_ids({**base, "uses": [{"kind": "workflow", "id": "flow"}]})
    assert not ac._llm_rule_ids({**base, "status": "paused"}) and not ac._llm_rule_ids({**base, "thread_id": ""})
    rules = [{"id": "r1", "use_llm": False, "tool": {"name": "run_command"}}, {"id": "r2", "use_llm": True},
             {"id": "r3", "use_llm": True}]
    assert ac._llm_rule_ids({**base, "rules": rules}) == {"r2", "r3"}
    assert ac._llm_rule_ids({**base, "rules": rules, "rule_uses": {"r2": [{"kind": "workflow", "id": "flow"}]}}) == {"r3"}
    assert ac._llm_rule_ids({**base, "rules": [*rules[:2], {**rules[2], "execution_target": {"kind": "workflow"}}]}) == {"r2"}
    assert not ac._llm_rule_ids({**base, "rules": rules[:1]})
