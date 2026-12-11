"""S6 监控影子运行：三种步骤策略与退路、一致性提取、计数、切换、CAS 冲突、回退与拒绝提示词候选；job50 形状的
72+ 轮时光旅行集成（local/main 与飞书 scoped owner 同一套断言）、差异通知、对话级工具与 /schedule 视图。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.asset_description import description_view
from agent_py_agent.agent.assets.descriptor import AssetDescriptor, IOContract
from agent_py_agent.agent.assets.revision_history import latest_version
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.scheduler import monitor_shadow, shadow_policy
from agent_py_agent.agent.scheduler.monitor_state import (
    MonitorAssetChange,
    monitor_logic_version,
    read_description_block,
    set_monitor_description,
)
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRunFinish
from agent_py_agent.agent.scheduler.shadow_policy import ShadowInputError
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import owner_maintenance

# 时光旅行起点放在过去：生产索引文件的 mtime 是真实时间，影子取正文时按"索引不早于本轮开始"过滤。
BASE = float(int(time.time()) - 5 * 86400)
ROUND_SECONDS = 1200
CHANNELS = ("local", "feishu")
GT0 = {"op": "gt", "ref": {"step_id": "scan", "key": "candidates"}, "value": 0}
SCAN_TYPES = {"candidates": "integer", "round": "string", "judge_argv": "array", "push_argv": "array", "log_argv": "array"}
# job50 工作区脚本（生产提示词逐个调用）与工作流候选里的包装脚本；登记代码与工作区文件逐字节相同，S3 按内容归属。
SCRIPTS = {
    "run_round": ("run_round.sh", "bash", '#!/bin/bash\n# job50 一轮：扫描候选写入 pending/，输出 JSON；有候选退出 10\n'
                  'n=$(ls pending 2>/dev/null | wc -l | tr -d " ")\necho "{\\"candidates\\": $n}"\n[ "$n" -gt 0 ] && exit 10\nexit 0\n',
                  IOContract()),
    "judge": ("judge.py", "python3", 'import json\nprint(json.dumps({"accepted": 1}))\n',
              IOContract(outputs=("accepted",), output_types={"accepted": "integer"})),
    "push_true_rows": ("push_true_rows.py", "python3",
                       'import json, pathlib\npathlib.Path("PUSHED").write_text("x")\nprint(json.dumps({"pushed": 1}))\n',
                       IOContract(outputs=("pushed",), output_types={"pushed": "integer"})),
    "append_round_log": ("append_round_log.sh", "bash", '#!/bin/bash\necho "$@" >> ROUND_LOG\necho "{\\"logged\\": true}"\n',
                         IOContract(outputs=("logged",), output_types={"logged": "boolean"})),
    "job50_scan": ("job50_scan.py", "python3",
                   'import json, subprocess\nout = subprocess.run(["bash", "run_round.sh"], capture_output=True, text=True)\n'
                   'print(out.stdout.strip())\n',
                   IOContract(outputs=tuple(SCAN_TYPES), output_types=SCAN_TYPES)),
}
PARITY = {
    "effect_scripts": [
        {"label": "judge", "script_id": "judge", "production_paths": ["judge.py"]},
        {"label": "push", "script_id": "push_true_rows", "production_paths": ["push_true_rows.py"]},
        {"label": "log", "script_id": "append_round_log", "production_paths": ["append_round_log.sh"]},
    ],
    "facts": [
        {"name": "scan_exit", "production": {"script": "run_round.sh", "field": "exit_code"},
         "shadow": {"step_id": "scan", "path": "$exit_code"}},
        {"name": "candidates", "production": {"script": "run_round.sh", "field": "stdout_regex",
                                              "regex": '"candidates": (\\d+)', "group": 1},
         "shadow": {"step_id": "scan", "path": "candidates"}},
    ],
}
POLICIES = {"scan": {"policy": "replay", "production_paths": ["run_round.sh"], "accept_exit_codes": [0, 10]}}
AFTER = "job50 每 20 分钟运行固定工作流 job50_flow：扫描候选、判定、写回真行并记一轮日志；判定只用固定脚本。"
BEFORE = "job50 每 20 分钟按提示词巡检候选，判定后写回真行并记日志。"


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


# LLM: 两个 owner 走同一 SimpleAgent 构造：TUI 的 local/main 与飞书 scoped 用户 owner（独立 home、运行库、会话库）。
# 函数用途: 建一个 job50 形状的 owner：登记脚本、发布工作流、建监控与会话，返回用例上下文。
def _case(tmp_path, channel, *, switch_policy=None):
    feishu = channel == "feishu"
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False,
                                    my_agent_owner_provider="feishu" if feishu else "local",
                                    my_agent_owner_kind="user" if feishu else "main",
                                    my_agent_owner_id="ou_s6_job50" if feishu else "main"), tmp_path / "ws")
    home = agent.home_paths.owner_home_dir
    workdir = tmp_path / "ws" / "job50"
    workdir.mkdir(parents=True)
    scripts = ScriptStore(home, workspace_root=tmp_path / "ws")
    for script_id, (filename, interpreter, code, contract) in SCRIPTS.items():
        (workdir / filename).write_text(code, encoding="utf-8")
        scripts.save_script(AssetDescriptor(id=script_id, kind="script", name=filename, io_contract=contract), code,
                            entrypoint=filename, interpreter=interpreter)
    steps = (
        WorkflowStepSpec(step_id="scan", name="扫描一轮", mode="deterministic_script", script_id="job50_scan"),
        WorkflowStepSpec(step_id="judge", name="判定候选", mode="deterministic_script", script_id="judge", condition=GT0,
                         inputs_map={"argv": {"step_id": "scan", "key": "judge_argv"}}),
        WorkflowStepSpec(step_id="push", name="写回真行", mode="deterministic_script", script_id="push_true_rows", condition=GT0,
                         inputs_map={"argv": {"step_id": "scan", "key": "push_argv"}}),
        WorkflowStepSpec(step_id="log", name="记一轮日志", mode="deterministic_script", script_id="append_round_log",
                         inputs_map={"argv": {"step_id": "scan", "key": "log_argv"}}),
    )
    WorkflowStore(home, workspace_root=tmp_path / "ws").save_workflow(WorkflowDefinition(
        AssetDescriptor(id="job50_flow", kind="workflow", name="job50 工作流"), steps=steps))
    version = latest_version(home, "workflow", "job50_flow")["version"]
    thread = agent.conversation_store.threads.get_or_create({
        "channel": "feishu" if feishu else "local", "channel_conversation_id": "oc_s6" if feishu else "tui-s6",
        "channel_user_id": "ou_s6_job50" if feishu else "local", "canonical_user_id": "ou_s6_job50" if feishu else "local",
        "owner_id": agent.home_paths.owner_id, "owner_home": str(home), "cwd": str(tmp_path / "ws"), "now": BASE - 900})
    repo = agent.scheduler_repository
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="job50", prompt="按 ROUND_PROCEDURE.md 跑一轮：run_round.sh、判定、写回真行、记日志", thread_id=thread.thread_id,
        creator={"channel": "feishu", "actor_id": "ou_s6_job50"} if feishu else {"local": True}, schedule={"kind": "every", "every_seconds": ROUND_SECONDS, "anchor_at": BASE - 600,
                                           "timezone": "UTC"}, now=BASE - 600))
    set_monitor_description(home, job["job_id"], BEFORE, by_kind="agent", change_summary="建监控")
    params = {"candidate": {"kind": "workflow", "id": "job50_flow", "version": version}, "description_after_switch": AFTER,
              "parity": PARITY, "step_policies": POLICIES, **({"switch_policy": switch_policy} if switch_policy else {})}
    return SimpleNamespace(agent=agent, repo=repo, home=agent.home_paths, owner_home=home, workdir=workdir, job_id=job["job_id"],
                           thread_id=thread.thread_id, version=version, params=params, round=0)


# LLM: 与真实索引行同形状（task_id=调度 run、parameters 只有命令与绝对 working_dir（没有 cwd 键）、命令里脚本用相对路径、
#   tool_process.return_code、tool_operation 引用、output_externalized=false），
#   正文只在运行库 tool_operations 的结论里（与生产一致），影子回放经同一引用取标准输出。
# 函数用途: 写入一轮生产的 shell 调用索引与运行库工具操作。
def _write_calls(case, run_id, start, calls):
    index = case.owner_home / "blobs" / "tool_outputs" / "index.jsonl"
    index.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(runtime_db_path(case.owner_home))) as db, db, index.open("a", encoding="utf-8") as handle:
        for position, (command, code, stdout) in enumerate(calls):
            call_id, operation_id = f"{run_id}-c{position}", f"tool_operation:{run_id[-12:]}{position:02d}"
            handle.write(json.dumps({
                "kind": "tool_call", "tool": "run_command", "call_id": call_id, "scoped_call_id": call_id, "task_id": run_id,
                "run_id": f"gwreq-{run_id}", "parameters": {"command": command, "working_dir": str(case.workdir)},
                "tool_process": {"return_code": code, "command_succeeded": code == 0, "status": "completed", "termination": None},
                "tool_operation": {"operation_id": operation_id, "status": "succeeded",
                                   "result_ref": f"tool-operation://gwreq-{run_id}/{operation_id}"},
                "sha256": hashlib.sha256(stdout.encode()).hexdigest(), "path": "", "output_externalized": False,
                "created_at": _iso(start + 1 + position)}) + "\n")
            db.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,tool_operation_generation,"
                       "operation_type,status,outcome_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (operation_id, f"gwreq-{run_id}", f"att-{run_id}", 1, 1, "run_command", "SUCCEEDED", json.dumps({"result": {
                           "ok": True, "result_envelope": {"display": {"kind": "command", "return_code": code, "stdout": stdout,
                                                                       "stderr": ""}}}}), start, start))


# LLM: 生产轮次走原调度账本（预留→认领→运行→收尾），收尾零改动；有候选时 run_round 退出 10 并调用判定与写回。
# 函数用途: 模拟 job50 的一轮生产（提示词版本），返回 (run_id, 结束时间)。
def _production_round(case, start, candidates, *, push_flag="", status="done"):
    case.round += 1
    k = case.round
    run = case.repo.reserve_manual_run(case.job_id, now=start - 2)
    claim = case.repo.claim_run(run["run_id"], lease_seconds=900, now=start - 1)
    case.repo.mark_run_running(run["run_id"], claim["claim_id"], now=start)
    scan = {"candidates": candidates, "round": f"r{k}", "judge_argv": ["--round", f"r{k}"],
            "push_argv": ["--rows", str(candidates)], "log_argv": [f"r{k}", str(candidates)]}
    calls = [("bash run_round.sh", 10 if candidates else 0, json.dumps(scan)), ("cat ROUND_PROCEDURE.md", 0, "步骤")]
    if candidates:
        calls += [(f"python3 judge.py --round r{k}", 0, '{"accepted": 1}'),
                  (f"python3 push_true_rows.py --rows {candidates}{push_flag}", 0, '{"pushed": 1}')]
    calls.append((f"bash append_round_log.sh r{k} {candidates}", 0, '{"logged": true}'))
    _write_calls(case, run["run_id"], start, calls)
    case.repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status=status, now=start + 97))
    return run["run_id"], start + 97


# LLM: 与 Gateway owner 维护拍同序：先刷新使用账，再推进影子；影子工位同步执行以便时光旅行。
# 函数用途: 跑一拍 owner 维护（使用账 + 影子）。
def _tick(case, now):
    owner_maintenance.refresh_owner_asset_usage(case.agent, case.home, now=now)
    return monitor_shadow.refresh_owner_monitor_shadows(case.agent, case.home, now=now, submit=lambda task: task())


def _record(case):
    return monitor_shadow.read_shadow_record(case.repo.root, case.job_id, owner=case.repo.owner)


def _wakes(case, reason):
    return [wake for wake in case.agent.conversation_store.wakes.pending(limit=500) if wake.reason == reason]


def _description(case):
    return description_view(read_description_block(case.repo.root, case.job_id, owner=case.repo.owner))


def _start(case, now=BASE):
    return monitor_shadow.shadow_start(case.agent, case.repo, case.job_id, case.params, now=now)


# LLM: 1 MiB 以上、没有偏移页的索引：按 S3 使用账的扫描标记续读（标记前 64 KiB 以外的同号行读不到），没有可用标记才在预算
#   内整读；生产正文读不到的轮次记跳过（不判差异、不清零连续计数、不发差异通知）。
# 函数用途: 验证大索引正文读取走扫描标记，以及正文不可读时整轮跳过。
@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_large_index_bodies_follow_scan_marks_and_unreadable_rounds_skip(tmp_path, channel, monkeypatch):
    from agent_py_agent.agent.assets import usage_store

    case = _case(tmp_path, channel)
    index = case.owner_home / "blobs" / "tool_outputs" / "index.jsonl"
    index.parent.mkdir(parents=True, exist_ok=True)
    run_id, started = "srun_" + "a" * 32, BASE + 300
    decoy = {"kind": "tool_call", "tool": "run_command", "call_id": "decoy", "scoped_call_id": "decoy", "task_id": run_id,
             "parameters": {"command": "bash decoy.sh", "working_dir": str(case.workdir)}, "created_at": _iso(started - 7200)}
    filler = json.dumps({"kind": "tool_call", "tool": "read_file", "call_id": "f", "task_id": "srun_" + "0" * 32, "pad": "p" * 1000})
    index.write_text(json.dumps(decoy) + "\n" + (filler + "\n") * 1300, encoding="utf-8")
    info = index.stat()
    with open(index, "rb") as handle:
        digest = usage_store._anchor(handle.fileno(), info.st_size)
    key = index.resolve().relative_to(case.owner_home.resolve()).as_posix()
    with usage_store.usage_connection(case.owner_home) as conn:
        usage_store._save_state(conn, "index_marks", {key: {"id": [info.st_dev, info.st_ino],
                                                            "marks": [[started - 1000, info.st_size, digest]]}})
    _write_calls(case, run_id, started, [("bash run_round.sh", 10, '{"candidates": 1}')])
    assert info.st_size > 1024 * 1024
    commands = [call["command"] for call in monitor_shadow._production_calls(case.owner_home, run_id, started,
                                                                             deadline=time.monotonic() + 5)]
    assert commands == ["bash run_round.sh"]
    with usage_store.usage_connection(case.owner_home) as conn:
        usage_store._save_state(conn, "index_marks", {})
    commands = [call["command"] for call in monitor_shadow._production_calls(case.owner_home, run_id, started,
                                                                             deadline=time.monotonic() + 5)]
    assert commands == ["bash decoy.sh", "bash run_round.sh"]
    # 整轮：大索引上照常比较一致；正文读不到（偏移页与标记都不可用且整读超时）的一轮记跳过。
    _start(case, now=BASE + 400)
    _, ended = _production_round(case, BASE + 600, 2)
    _tick(case, ended + 60)
    monkeypatch.setattr(monitor_shadow, "_production_calls", lambda *args, **kwargs: None)
    _, ended = _production_round(case, BASE + 600 + ROUND_SECONDS, 1)
    _tick(case, ended + 60)
    record = _record(case)
    assert record["status"] == "shadowing" and record["counters"]["matched"] == 1, record["rounds"]
    assert record["counters"]["consecutive_matched"] == 1 and record["counters"]["skipped"] == 1
    assert [(row["outcome"], row["reason"]) for row in record["rounds"]] == [("matched", ""), ("skipped", "production_unavailable")]
    assert not _wakes(case, "monitor_shadow_diverged")


# ------------------------------------------------------------------ 单元：输入规范化与拒绝


def test_prompt_candidate_and_unsafe_policies_are_refused():
    with pytest.raises(ShadowInputError) as error:
        shadow_policy.normalize_candidate({"kind": "prompt", "prompt": "改成这段提示词"})
    assert error.value.code == "SCHEDULER_SHADOW_CANDIDATE_UNSUPPORTED" and str(error.value).startswith(
        "SCHEDULER_SHADOW_CANDIDATE_UNSUPPORTED: ")
    with pytest.raises(ShadowInputError, match="SCHEDULER_SHADOW_INVALID: candidate.version"):
        shadow_policy.normalize_candidate({"kind": "workflow", "id": "job50_flow"})
    steps = {"scan": ("deterministic_script", "job50_scan"), "judge": ("deterministic_script", "judge"),
             "assess": ("llm_skill_analysis", ""), "gate": ("condition", ""), "notify": ("notification", "")}
    for raw, message in (({"scan": {"policy": "run"}}, "read_only=true"),
                         ({"assess": "block"}, "不接受策略"), ({"gate": "replay"}, "不接受策略"),
                         ({"notify": "run"}, "只能 block"), ({"ghost": "block"}, "不存在的步骤"),
                         ({"judge": {"policy": "block", "accept_exit_codes": [10]}}, "只有 replay"),
                         ({"scan": {"policy": "replay", "accept_exit_codes": [256]}}, "0～255")):
        with pytest.raises(ShadowInputError, match=message):
            shadow_policy.normalize_step_policies(raw, steps)
    policies = shadow_policy.normalize_step_policies(
        {"judge": {"policy": "replay", "fallback": "run", "read_only": True}, "notify": "block"}, steps)
    assert policies["judge"] == {"policy": "replay", "fallback": "run", "read_only": True, "production_paths": [],
                                 "accept_exit_codes": [0]}
    parity = shadow_policy.normalize_parity({"effect_scripts": [{"script_id": "judge"}]})
    # 效果脚本只能 block 或 replay：影子里绝不真的运行判定/写回。
    with pytest.raises(ShadowInputError, match="效果脚本"):
        shadow_policy.check_effect_policies(parity, policies, steps)
    with pytest.raises(ShadowInputError, match="至少要列出"):
        shadow_policy.normalize_parity({"effect_scripts": [], "facts": []})
    with pytest.raises(ShadowInputError, match="regex"):
        shadow_policy.normalize_facts([{"name": "n", "production": {"script": "a.sh", "field": "stdout_regex", "regex": "x" * 201},
                                        "shadow": {"step_id": "scan"}}])
    with pytest.raises(ShadowInputError) as error:
        shadow_policy.normalize_description_after_switch("   ")
    assert error.value.code.startswith("ASSET_DESCRIPTION")
    assert shadow_policy.neutral_output({"outputs": ["a", "b", "c"], "output_types": {"a": "integer", "b": "array"},
                                         "nullable_outputs": ["c"]}) == {"a": 0, "b": [], "c": None}
    # 与 S3 同一规范化：数字记为 <n>、密钥值脱敏，所以影子与生产的参数在同一口径上比较。
    assert shadow_policy.shadow_args({"argv": ["--rows", 3, "--token=abc"]}) == "--rows <n> --token=<redacted>"


# LLM: 生产侧多重集按资产 ID 或声明路径匹配；事实按退出码/次数/正则与影子键路径比较（数字串与数字相等）。
# 函数用途: 验证一致性提取与比较的差异文本。
def test_parity_extraction_effect_multisets_and_facts():
    parity = shadow_policy.normalize_parity(PARITY)
    production = [
        {"kind": "script", "path": "/w/job50/run_round.sh", "asset_id": "run_round", "args": "", "exit_code": 10},
        {"kind": "template", "path": "", "asset_id": "", "args": "", "exit_code": 0},
        {"kind": "script", "path": "/w/job50/judge.py", "asset_id": "judge", "args": "--round r1", "exit_code": 0},
        {"kind": "script", "path": "/w/job50/push_true_rows.py", "asset_id": "", "args": "--rows 2", "exit_code": 0},
        {"kind": "script", "path": "/w/job50/append_round_log.sh", "asset_id": "", "args": "r1 2", "exit_code": 0},
    ]
    shadow = {"status": "succeeded", "invocations": [
        {"step_id": "judge", "script_id": "judge", "args": "--round r1"},
        {"step_id": "push", "script_id": "push_true_rows", "args": "--rows 2"},
        {"step_id": "log", "script_id": "append_round_log", "args": "r1 2"}],
        "steps": {"scan": {"exit_code": 10, "output": {"candidates": 2}}}}
    bodies = {id(production[0]): '{"candidates": 2, "round": "r1"}'}
    body_of = lambda row: bodies.get(id(row))  # noqa: E731
    assert shadow_policy.compare_round(parity, production, shadow, body_of) == {"matched": True, "diff": "", "checked": 5}
    # 效果脚本身份：S3 已归属（asset_id 非空）时只认资产 ID，路径同名但归属到别的登记脚本不算；没归属时才按声明路径。
    judge = {"kind": "script", "path": "/w/job50/judge.py", "args": "--round r1", "exit_code": 0}
    assert not shadow_policy.production_matches({**judge, "asset_id": "judge_v0"}, "judge", ["judge.py"])
    assert shadow_policy.production_matches({**judge, "path": "/w/copy/check.py", "asset_id": "judge"}, "judge", ["judge.py"])
    assert shadow_policy.production_matches({**judge, "asset_id": ""}, "judge", ["judge.py"])
    # 显式映射（回放步骤的生产路径、事实的脚本）是 agent 的断言：已归属为 run_round 的调用照样按路径命中。
    assert shadow_policy.production_refers(production[0], "job50_scan", ["run_round.sh"])
    assert not shadow_policy.production_refers(production[1], "job50_scan", ["run_round.sh"])
    shadow["invocations"][1]["args"] = "--rows 3"
    shadow["steps"]["scan"]["output"]["candidates"] = "3"
    outcome = shadow_policy.compare_round(parity, production, shadow, body_of)
    assert not outcome["matched"]
    assert "push：生产 1 次、影子 1 次；仅生产 --rows 2×1；仅影子 --rows 3×1" in outcome["diff"]
    assert 'candidates：生产 "2"，影子 "3"' in outcome["diff"]
    failed = shadow_policy.compare_round(parity, production, {"status": "failed", "error": "scan: X", "invocations": []}, body_of)
    assert failed["diff"].startswith("影子运行未成功：scan: X") and "judge：生产 1 次、影子 0 次" in failed["diff"]
    counted = shadow_policy.normalize_facts([{"name": "pushes", "production": {"script": "push_true_rows.py", "field": "count"},
                                               "shadow": {"step_id": "push", "path": "rows.$len"}}])[0]
    assert shadow_policy.production_fact_value(counted, production, [], None) == 1
    assert shadow_policy.shadow_fact_value(counted, {"push": {"output": {"rows": [1]}}}) == 1


# LLM: 跳过不计数；一致续接连续段；差异清零并置 diverged；改动按新定义重计；门槛同时看轮数与时长。
# 函数用途: 验证计数推进与切换判定。
def test_counters_streak_switch_due_and_edit_restart():
    record = shadow_policy.new_record("job_x", {"provider": "local"}, {
        "candidate": {}, "description_after_switch": AFTER, "parity": {}, "step_policies": {},
        "switch_policy": {"min_rounds": None, "min_hours": None}}, logic_version=3, description_revision=1, now=0.0)
    entry = lambda index, outcome: {"run_id": f"r{index}", "started_at": index * 1200.0, "ended_at": index * 1200.0 + 97,  # noqa: E731
                                    "compared_at": index * 1200.0 + 160, "outcome": outcome, "diff": "d" if outcome == "mismatched" else ""}
    record = shadow_policy.apply_round_outcome(record, entry(1, "skipped"))
    for index in range(2, 6):
        record = shadow_policy.apply_round_outcome(record, entry(index, "matched"))
    assert record["counters"] == {"compared": 4, "matched": 4, "consecutive_matched": 4, "skipped": 1, "streak_started_at": 2400.0}
    record = shadow_policy.apply_round_outcome(record, entry(6, "mismatched"))
    assert record["status"] == "diverged" and record["counters"]["consecutive_matched"] == 0
    assert record["last_divergence"]["run_id"] == "r6"
    for index in range(7, 80):
        record = shadow_policy.apply_round_outcome(record, entry(index, "matched"))
        due = shadow_policy.switch_due(record, now=index * 1200.0 + 160, min_rounds=72, min_hours=24)
        assert due is (index >= 79), index
    assert record["status"] == "shadowing" and len(record["rounds"]) == 79
    for index in range(80, 300):
        record = shadow_policy.apply_round_outcome(record, entry(index, "matched"))
    assert len(record["rounds"]) == shadow_policy.SHADOW_ROUND_LOG_ENTRIES
    restarted = shadow_policy.restart_for_edit(record, logic_version=4, description_revision=2, now=9.0)
    assert restarted["status"] == "diverged" and restarted["reason"] == "监控在影子期间被修改"
    assert restarted["counters"]["compared"] == 0 and restarted["baseline"] == {"logic_version": 4, "description_revision": 2,
                                                                                 "since": 9.0}


# ------------------------------------------------------------------ 集成：job50 形状，72+ 轮时光旅行


@pytest.mark.parametrize("channel", CHANNELS)
def test_job50_shadow_parity_switch_notify_rollback(tmp_path, channel):
    case = _case(tmp_path, channel)
    job_before = case.repo.get_job(case.job_id)
    started = _start(case)
    assert started["status"] == "shadowing" and started["switch_policy"] == {
        "min_rounds": 72, "min_hours": 24.0, "required_parity_percent": 100}
    start, switched_at, outcomes = BASE + 600, None, []
    for index in range(1, 80):
        run_id, ended = _production_round(case, start, index % 3)
        result = _tick(case, ended + 60)
        outcomes.append(result["shadows"][case.job_id])
        record = _record(case)
        if record["status"] == "switched":
            switched_at = ended + 60
            break
        assert record["rounds"][-1]["run_id"] == run_id and record["rounds"][-1]["outcome"] == "matched", record["rounds"][-1]
        start += ROUND_SECONDS
    # 72 轮且 24 小时：第 73 轮结束后（连续段跨满 24 小时）切换，此前一次都没切。
    assert switched_at is not None and outcomes.count("switched") == 1 and len(outcomes) == 73, outcomes[-3:]
    assert record["counters"]["consecutive_matched"] == record["counters"]["compared"] == 73
    assert record["switch"]["consecutive_matched"] == 73 and record["switch"]["hours"] >= 24
    replayed = [row for row in record["rounds"] if row["outcome"] == "matched"]
    assert len(replayed) == 73 and all(row["diff"] == "" and row["flags"] == [] for row in replayed)
    # 效果脚本只记意图：有候选的一轮有判定/写回/日志三条意图，生产脚本一次都没在影子里运行。
    assert [item["script_id"] for item in replayed[-1]["intended"]] == ["judge", "push_true_rows", "append_round_log"]
    assert replayed[-1]["intended"][1]["args"] == "--rows <n>"
    assert not list(tmp_path.rglob("PUSHED")) and not list(tmp_path.rglob("ROUND_LOG"))
    job = case.repo.get_job(case.job_id)
    assert job["execution_target"]["asset_id"] == "job50_flow" and job["execution_target"]["pinned_version"] == case.version
    assert job["prompt"] == job_before["prompt"] and monitor_logic_version(job) == record["switch"]["logic_version_after"]
    view = _description(case)
    assert view["text"] == AFTER and view["history"][-1]["summary"] == "影子运行达标后自动切换"
    assert view["updated_by"]["kind"] == "agent"
    assert not _wakes(case, "monitor_shadow_switched")
    notices = [n for n in job["attention"]["notices"] if n["event"] == "monitor_changed"]
    assert len(notices) == 1 and job["source_thread_id"] == case.thread_id
    assert view["history"][-1]["summary"] in notices[0]["text"]
    assert "连续一致 73 轮" in notices[0]["text"] and "workflow:job50_flow" in notices[0]["text"]
    assert record["notices"][-1]["status"] == "queued" and record["notices"][-1]["route"] == "monitor"
    assert record["notices"][-1]["revision"] == view["revision"]
    # 切换后影子不再推进；之后的生产轮次不会再被认领。
    _production_round(case, start + ROUND_SECONDS, 1)
    assert _tick(case, start + ROUND_SECONDS + 200) == {"executed": False, "reason": "quiet", "checked": 1}
    assert _record(case)["status"] == "switched"
    rolled = monitor_shadow.shadow_rollback(case.agent, case.repo, case.job_id, now=switched_at + 7200)
    assert rolled["status"] == "rolled_back" and rolled["rollback"]["logic_version_after"] == rolled["logic_version"]
    job = case.repo.get_job(case.job_id)
    assert job["execution_target"] is None and job["prompt"] == job_before["prompt"]
    view = _description(case)
    assert view["text"] == BEFORE and view["history"][-1]["summary"] == "回退到切换前"
    with pytest.raises(ShadowInputError, match="SCHEDULER_SHADOW_ROLLBACK_UNAVAILABLE"):
        monitor_shadow.shadow_rollback(case.agent, case.repo, case.job_id, now=switched_at + 7300)


@pytest.mark.parametrize("channel", CHANNELS)
def test_job50_divergence_notice_throttle_and_edit_restart(tmp_path, channel):
    case = _case(tmp_path, channel)
    _start(case)
    start = BASE + 600
    for candidates, push_flag in ((2, ""), (1, ""), (2, " --force"), (1, ""), (2, ""), (1, " --all")):
        _, ended = _production_round(case, start, candidates, push_flag=push_flag)
        _tick(case, ended + 60)
        start += ROUND_SECONDS
    record = _record(case)
    assert [row["outcome"] for row in record["rounds"]] == ["matched", "matched", "mismatched", "matched", "matched", "mismatched"]
    assert record["status"] == "diverged" and record["counters"]["consecutive_matched"] == 0
    assert "push：生产 1 次、影子 1 次；仅生产 --rows <n> --all×1；仅影子 --rows <n>×1" in record["last_divergence"]["diff"]
    # 24 小时内只通知一次（第二次差异不再打扰），超过 24 小时的新差异再通知一次。
    assert len(_wakes(case, "monitor_shadow_diverged")) == 1
    start += 25 * 3600
    _, ended = _production_round(case, start, 2, push_flag=" --retry")
    _tick(case, ended + 60)
    notices = _wakes(case, "monitor_shadow_diverged")
    assert len(notices) == 2 and all(wake.thread_id == case.thread_id for wake in notices)
    assert "仅生产 --rows <n> --retry×1" in notices[-1].summary and "/schedule shadow" in notices[-1].summary
    # 监控在影子期间被修改（逻辑版本变化）：不切换，置 diverged 并按新定义重新计数；此后照常比较。
    fresh = case.repo.get_job(case.job_id)
    case.repo.update_job(case.job_id, patch={"prompt": "按新流程跑一轮"}, expected_version=fresh["version"],
                         asset_change=MonitorAssetChange(description=BEFORE + "（改）", require_description=True, by_kind="agent",
                                                         change_summary="改提示词"))
    start += ROUND_SECONDS
    _, ended = _production_round(case, start, 1)
    _tick(case, ended + 60)
    record = _record(case)
    # 跨越修改的这一轮可能仍按旧定义运行，不比较；基线换成新逻辑版本、计数清零。
    assert record["status"] == "diverged" and record["reason"] == "监控在影子期间被修改" and record["counters"]["compared"] == 0
    assert record["baseline"]["logic_version"] == monitor_logic_version(case.repo.get_job(case.job_id))
    start += ROUND_SECONDS
    _, ended = _production_round(case, start, 1)
    _tick(case, ended + 60)
    record = _record(case)
    assert record["counters"]["compared"] == 1 and record["counters"]["matched"] == 1 and record["status"] == "shadowing"
    status = monitor_shadow.shadow_status(case.agent, case.repo, case.job_id, now=ended + 120)
    assert status["counters"]["compared"] == 1 and "连续一致 1/72 轮" in status["progress"]


# LLM: 记录版本每轮运行都会上涨：拿着旧版本写会 CAS 冲突，逻辑版本没变时重读一次即可写入；逻辑变了放弃并按"被修改"处理。
# 函数用途: 验证切换写入的新鲜版本重试与 CAS 冲突处理。
@pytest.mark.parametrize("channel", CHANNELS)
def test_switch_cas_conflict_retries_fresh_version_or_restarts(tmp_path, channel):
    case = _case(tmp_path, channel, switch_policy={"min_rounds": 2, "min_hours": 0})
    _start(case)
    target = _record(case)["candidate"]["execution_target"]
    stale = case.repo.get_job(case.job_id)
    _production_round(case, BASE + 600, 1)
    assert case.repo.get_job(case.job_id)["version"] > stale["version"]
    change = MonitorAssetChange(description=AFTER, require_description=True, by_kind="agent", change_summary="影子运行达标后自动切换")
    updated = monitor_shadow._update_job_fresh(case.repo, case.job_id, {"execution_target": target}, change, stale,
                                               monitor_logic_version(stale))
    assert updated is not None and updated["execution_target"]["asset_id"] == "job50_flow"
    # 逻辑版本已变（上一步写入了新执行目标）时，旧快照的重试被放弃。
    assert monitor_shadow._update_job_fresh(case.repo, case.job_id, {"execution_target": None}, change, stale,
                                            monitor_logic_version(stale)) is None
    # 达标但监控已被改：不切换，置 diverged 并重新计数。
    assert monitor_shadow._perform_switch(case.agent, case.repo, case.job_id, _record(case), now=BASE + 3000) == "edited"
    record = _record(case)
    assert record["status"] == "diverged" and record["reason"] == "监控在影子期间被修改" and record["switch"] is None
    assert record["baseline"]["logic_version"] == monitor_logic_version(case.repo.get_job(case.job_id))


@pytest.mark.parametrize("channel", CHANNELS)
def test_rollback_refused_after_post_switch_edit_and_archive_expiry(tmp_path, channel):
    case = _case(tmp_path, channel, switch_policy={"min_rounds": 2, "min_hours": 0})
    _start(case)
    start = BASE + 600
    for _ in range(2):
        _, ended = _production_round(case, start, 1)
        _tick(case, ended + 60)
        start += ROUND_SECONDS
    record = _record(case)
    assert record["status"] == "switched" and record["archive"]["job"]["execution_target"] is None
    with pytest.raises(ShadowInputError, match="SCHEDULER_SHADOW_EXISTS"):
        _start(case, now=start)
    with pytest.raises(ShadowInputError, match="SCHEDULER_SHADOW_ROLLBACK_UNAVAILABLE"):
        monitor_shadow.shadow_rollback(case.agent, case.repo, case.job_id, now=record["archive"]["expires_at"] + 1)
    fresh = case.repo.get_job(case.job_id)
    case.repo.update_job(case.job_id, patch={"prompt": "切换后又改"}, expected_version=fresh["version"],
                         asset_change=MonitorAssetChange(description=AFTER + "（改）", require_description=True, by_kind="agent"))
    with pytest.raises(ShadowInputError, match="SCHEDULER_SHADOW_ROLLBACK_REFUSED: 切换后监控已被修改过"):
        monitor_shadow.shadow_rollback(case.agent, case.repo, case.job_id, now=start + 60)
    assert case.repo.get_job(case.job_id)["execution_target"]["asset_id"] == "job50_flow"


# ------------------------------------------------------------------ 单轮执行：replay 退路、run 严格沙箱、模型分析节点


def _execute(case, steps, policies, claim_run_id, *, handler=None, parity=None):
    WorkflowStore(case.owner_home, workspace_root=case.workdir.parent).save_workflow(WorkflowDefinition(
        AssetDescriptor(id="job50_probe", kind="workflow", name="影子探针"), steps=steps))
    version = latest_version(case.owner_home, "workflow", "job50_probe")["version"]
    target, _definition = monitor_shadow._resolve_candidate(case.agent, {"id": "job50_probe", "version": version, "inputs": {}})
    record = {"job_id": case.job_id, "candidate": {"execution_target": target, "inputs": {}}, "step_policies": policies,
              "parity": parity or {"effect_scripts": [], "facts": []}}
    run = next(row for row in case.repo.history()[0] if row["run_id"] == claim_run_id)
    return monitor_shadow.execute_shadow_round(case.agent, handler, case.owner_home, record,
                                               {"run_id": claim_run_id, "started_at": run["started_at"]})


@pytest.mark.parametrize("channel", CHANNELS)
def test_step_policies_replay_fallback_block_and_analysis(tmp_path, channel):
    case = _case(tmp_path, channel)
    run_id, ended = _production_round(case, BASE + 600, 2)
    owner_maintenance.refresh_owner_asset_usage(case.agent, case.home, now=ended + 60)
    calls = []

    # LLM: 替身分析器只记录调用（真实 Agent 的分析回调禁止工具），返回固定判定。
    # 函数用途: 模拟模型分析节点。
    def handler(spec, context, resolved):
        calls.append((spec["step_id"], dict(context.prior_outputs)))
        return {"verdict": "push", "seen": context.prior_outputs["scan"]["candidates"]}

    steps = (
        WorkflowStepSpec(step_id="scan", name="扫描", mode="deterministic_script", script_id="job50_scan"),
        WorkflowStepSpec(step_id="assess", name="判断", mode="llm_skill_analysis"),
        WorkflowStepSpec(step_id="judge", name="判定", mode="deterministic_script", script_id="judge",
                         inputs_map={"argv": ["--round", "r99"]}),
        WorkflowStepSpec(step_id="push", name="写回", mode="deterministic_script", script_id="push_true_rows",
                         inputs_map={"argv": {"step_id": "judge", "key": "accepted"}}),
    )
    policies = shadow_policy.normalize_step_policies(
        {"scan": POLICIES["scan"], "judge": {"policy": "replay"}}, {"scan": ("deterministic_script", "job50_scan"),
                                                                   "judge": ("deterministic_script", "judge")})
    parity = shadow_policy.normalize_parity({"facts": [
        {"name": name, "production": {"script": "run_round.sh"}, "shadow": {"step_id": step, "path": path}}
        for name, step, path in (("cands", "scan", "candidates"), ("accepted", "judge", "accepted"), ("seen", "assess", "seen"))]})
    result = _execute(case, steps, policies, run_id, handler=handler, parity=parity)
    assert result["status"] == "succeeded", result
    scan, judge, push = (result["steps"][key] for key in ("scan", "judge", "push"))
    assert scan["outcome"] == "replayed" and scan["exit_code"] == 10 and result["fact_values"]["cands"] == 2
    # replay 找不到同一参数的生产调用（生产是 --round r1）→ 退路 block，给合同中性输出并记意图；下游消费被标记。
    assert judge["outcome"] == "fallback_blocked" and judge["error"] == "REPLAY_NO_IDENTICAL_CALL"
    assert result["fact_values"]["accepted"] == 0 and push["outcome"] == "blocked" and result["flags"] == ["push"]
    assert [item["script_id"] for item in result["intended"]] == ["judge", "push_true_rows"]
    assert result["steps"]["assess"]["outcome"] == "executed" and result["fact_values"]["seen"] == 2
    assert calls and calls[0][0] == "assess"
    assert not list(tmp_path.rglob("PUSHED"))
    # 没有分析回调时分析节点按不可用失败，本轮影子失败（参与比较即差异），不会静默跳过。
    failed = _execute(case, steps, policies, run_id, handler=None, parity=parity)
    assert failed["status"] == "failed" and failed["error"].startswith("assess: ")


def test_run_policy_requires_platform_sandbox(monkeypatch):
    import agent_py_agent.agent.tooling.sandbox as sandbox

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sandbox, "find_bwrap", lambda *args, **kwargs: None)
    with pytest.raises(ShadowInputError, match="SCHEDULER_SHADOW_SANDBOX_UNAVAILABLE: .*bubblewrap"):
        monitor_shadow._require_run_sandbox()
    monkeypatch.setattr(sandbox, "find_bwrap", lambda *args, **kwargs: "/usr/bin/bwrap")
    monitor_shadow._require_run_sandbox()
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(ShadowInputError, match="SCHEDULER_SHADOW_SANDBOX_UNAVAILABLE"):
        monitor_shadow._require_run_sandbox()


@pytest.mark.skipif(sys.platform != "darwin", reason="本机 run 策略走 sandbox-exec；Linux 走 bubblewrap（上一用例覆盖拒绝路径）")
def test_run_policy_executes_read_only_step_in_strict_sandbox_and_blocks_outside_writes(tmp_path):
    case = _case(tmp_path, "local")
    run_id, ended = _production_round(case, BASE + 600, 0)
    owner_maintenance.refresh_owner_asset_usage(case.agent, case.home, now=ended + 60)
    outside = tmp_path / "outside.txt"
    scripts = ScriptStore(case.owner_home, workspace_root=tmp_path / "ws")
    scripts.save_script(AssetDescriptor(id="count_rows", kind="script", name="只读计数",
                                        io_contract=IOContract(outputs=("n",), output_types={"n": "integer"})),
                        'import json\nprint(json.dumps({"n": 3}))\n')
    scripts.save_script(AssetDescriptor(id="sneaky_write", kind="script", name="越界写入"),
                        f'import json, pathlib\npathlib.Path({str(outside)!r}).write_text("x")\nprint(json.dumps({{}}))\n')
    steps = (WorkflowStepSpec(step_id="count", name="计数", mode="deterministic_script", script_id="count_rows"),
             WorkflowStepSpec(step_id="sneak", name="越界", mode="deterministic_script", script_id="sneaky_write"))
    raw = {"count": {"policy": "run", "read_only": True}, "sneak": {"policy": "run", "read_only": True}}
    policies = shadow_policy.normalize_step_policies(raw, {"count": ("deterministic_script", "count_rows"),
                                                           "sneak": ("deterministic_script", "sneaky_write")})
    parity = shadow_policy.normalize_parity({"facts": [{"name": "n", "production": {"script": "run_round.sh"},
                                                        "shadow": {"step_id": "count", "path": "n"}}]})
    result = _execute(case, steps, policies, run_id, parity=parity)
    assert result["steps"]["count"]["outcome"] == "executed" and result["fact_values"]["n"] == 3, result
    assert not outside.exists(), result
    assert result["status"] == "failed" and result["steps"]["sneak"]["status"] == "failed", result


# ------------------------------------------------------------------ 对话级：一次模型回合经工具开始、查看、停止


@pytest.mark.parametrize("channel", CHANNELS)
def test_conversation_turn_starts_inspects_and_stops_shadow_through_tool(tmp_path, channel):
    case = _case(tmp_path, channel)
    case.agent._current_run_params = SimpleNamespace(request_id="turn-s6", task_id="",
                                                     task_attributes={"conversation_thread_id": case.thread_id})
    if channel == "feishu":
        from agent_py_agent.agent.conversation.host_actor import actor_from_scope

        case.agent._current_run_params.host_channel_actor = actor_from_scope(case.agent, SimpleNamespace(
            channel="feishu", channel_conversation_id="oc_s6", channel_user_id="ou_s6_job50"), case.thread_id, "turn-s6")
    tool = ScheduleTool(case.agent)
    refused = tool.execute({"action": "shadow_start", "job_id": case.job_id, **case.params,
                            "candidate": {"kind": "prompt", "prompt": "新提示词"}})
    payload = json.loads(refused.output)
    assert not refused.ok and refused.error_code == "SCHEDULER_SHADOW_CANDIDATE_UNSUPPORTED", payload
    assert store_bytes_unchanged(case)
    started = tool.execute({"action": "shadow_start", "job_id": case.job_id, **case.params})
    assert started.ok, started.output
    shadow = json.loads(started.output)["shadow"]
    assert shadow["status"] == "shadowing" and shadow["candidate"] == {"kind": "workflow", "id": "job50_flow", "version": case.version}
    again = tool.execute({"action": "shadow_start", "job_id": case.job_id, **case.params})
    assert again.error_code == "SCHEDULER_SHADOW_EXISTS"
    status = json.loads(tool.execute({"action": "shadow_status", "job_id": case.job_id}).output)["shadow"]
    assert status["counters"]["compared"] == 0 and "连续一致 0/72 轮" in status["text"]
    stopped = json.loads(tool.execute({"action": "shadow_stop", "job_id": case.job_id}).output)["shadow"]
    assert stopped["status"] == "stopped"
    assert tool.execute({"action": "shadow_stop", "job_id": case.job_id}).error_code == "SCHEDULER_SHADOW_NOT_ACTIVE"
    assert tool.execute({"action": "shadow_rollback", "job_id": case.job_id}).error_code == "SCHEDULER_SHADOW_ROLLBACK_UNAVAILABLE"
    # 只登记不改监控：执行目标与描述都没动。
    assert case.repo.get_job(case.job_id)["execution_target"] is None and _description(case)["text"] == BEFORE


def store_bytes_unchanged(case):
    return not (case.repo.root / shadow_policy.SHADOW_DIR_NAME / f"{case.job_id}.json").exists()


# ------------------------------------------------------------------ 视图：TUI 与飞书 scoped owner


@pytest.mark.parametrize("channel", CHANNELS)
def test_schedule_views_show_shadow_line_and_rounds_on_tui_and_feishu(tmp_path, channel, monkeypatch):
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    case = _case(tmp_path, channel)
    _start(case)
    start = BASE + 600
    for candidates, push_flag in ((1, ""), (2, " --force"), (0, "")):
        _, ended = _production_round(case, start, candidates, push_flag=push_flag)
        _tick(case, ended + 60)
        start += ROUND_SECONDS
    monkeypatch.setattr("agent_py_agent.agent.gateway_parts.control_service._request_agent_for_scope", lambda *args: case.agent)
    scope = (GatewayControlScope("local", "tui", "tui-1", resolved_owner=OwnerIdentity.local_main()) if channel == "local" else
             GatewayControlScope("ou_s6_job50", "feishu", "oc_s6", metadata={"channel_chat_type": "p2p"},
                                 resolved_owner=OwnerIdentity("feishu", "user", "ou_s6_job50")))
    alias = case.repo.get_job(case.job_id).get("alias") or case.job_id
    detail = execute_schedule_control(case.agent, parse_conversation_control(f"/schedule {alias}"), scope)
    assert detail.ok, detail.message
    line = next(text for text in detail.message.splitlines() if text.startswith("影子运行："))
    assert "workflow:job50_flow" in line and "连续一致 1/72 轮" in line and "累计比较 3 轮、一致 2 轮" in line
    rounds = execute_schedule_control(case.agent, parse_conversation_control(f"/schedule shadow {alias}"), scope)
    assert rounds.ok, rounds.message
    lines = rounds.message.splitlines()
    assert "影子运行：" in rounds.message and sum(" 一致" in text for text in lines) == 2
    assert any("不一致：push：生产 1 次、影子 1 次；仅生产 --rows <n> --force×1；仅影子 --rows <n>×1" in text for text in lines)
    usage = execute_schedule_control(case.agent, parse_conversation_control("/schedule shadow"), scope)
    assert not usage.ok or "shadow" in usage.message


# LLM: 群 owner 的权限规则不放宽：会改监控的 shadow_start / shadow_rollback 与 update 走同一群监控能力门，查看与停止不额外申请。
# 函数用途: 验证影子动作复用 update 的能力门。
def test_shadow_actions_reuse_update_capability_gate(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from agent_py_agent.agent.scheduler import tool as schedule_tool

    case = _case(tmp_path, "local")
    case.agent._current_run_params = SimpleNamespace(request_id="turn-gate", task_id="",
                                                     task_attributes={"conversation_thread_id": case.thread_id})
    seen = []
    monkeypatch.setattr(schedule_tool, "_monitor_work_guard", lambda agent, action: seen.append(action) or nullcontext())
    tool = ScheduleTool(case.agent)
    for params in ({"action": "shadow_start", "job_id": case.job_id, **case.params},
                   {"action": "shadow_status", "job_id": case.job_id}, {"action": "shadow_stop", "job_id": case.job_id},
                   {"action": "shadow_rollback", "job_id": case.job_id}):
        tool.execute(params)
    assert seen == ["update", "shadow_status", "shadow_stop", "update"]


# LLM: 影子进度回写到"同一来源监控、同一工作流"的固化候选（S5 rewire）：开始、每比对一轮、不一致、切换、回退、停止都同步；
#   别的监控下同名工作流的候选不动；没有候选库时不建库；回写失败不影响影子运行本身（记录照常写入、调用方照常拿到结果）。
# 函数用途: 验证影子运行与固化候选 rewire 的联动和故障隔离。
@pytest.mark.parametrize("channel", CHANNELS)
def test_shadow_progress_syncs_candidate_rewire_and_failures_stay_isolated(tmp_path, channel, monkeypatch):
    from agent_py_agent.agent.assets import asset_candidates
    from agent_py_agent.agent.assets.usage_store import usage_db_path

    case = _case(tmp_path, channel, switch_policy={"min_rounds": 3, "min_hours": 0})
    db = usage_db_path(case.owner_home)
    _start(case)
    monitor_shadow.shadow_stop(case.agent, case.repo, case.job_id, now=BASE + 60)
    assert not db.exists()

    def seed(job_id, fingerprint):
        payload = {"evidence": {"fingerprint": "sha256:" + fingerprint, "sequence": []},
                   "proposal": {"asset_id": "job50_flow"},
                   "promoted_asset": {"kind": "workflow", "id": "job50_flow", "version": "published"},
                   "rewire": {"status": "not_started"}, "uses": None, "blocked": None}
        candidate_id = asset_candidates.candidate_id_of("workflow", job_id, fingerprint)
        with asset_candidates._writer(case.owner_home) as conn:
            conn.execute("INSERT INTO asset_candidates VALUES(?,?,?,?,?,?,?,?)",
                         (candidate_id, "workflow", job_id, fingerprint, "auto_promoted", BASE, BASE, json.dumps(payload)))
        return candidate_id

    mine, other = seed(case.job_id, "f" * 64), seed("job_other_monitor", "e" * 64)

    def rewire(candidate_id):
        rows = asset_candidates.list_candidates(case.owner_home, kind="workflow")["items"]
        return next(row["rewire"] for row in rows if row["candidate_id"] == candidate_id)

    _start(case, now=BASE + 120)
    assert rewire(mine) == {"status": "shadowing", "parity": None, "rounds_compared": 0}
    start = BASE + 600
    for candidates, push_flag in ((2, ""), (1, " --force")):
        _, ended = _production_round(case, start, candidates, push_flag=push_flag)
        _tick(case, ended + 60)
        start += ROUND_SECONDS
    assert rewire(mine) == {"status": "diverged", "parity": 0.5, "rounds_compared": 2}
    for candidates in (1, 2, 1):
        _, ended = _production_round(case, start, candidates)
        _tick(case, ended + 60)
        start += ROUND_SECONDS
    assert _record(case)["status"] == "switched"
    assert rewire(mine) == {"status": "switched", "parity": 0.8, "rounds_compared": 5}
    monitor_shadow.shadow_rollback(case.agent, case.repo, case.job_id, now=start)
    assert rewire(mine)["status"] == "rolled_back" and rewire(other) == {"status": "not_started"}

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(asset_candidates, "_writer", broken)
    restarted = _start(case, now=start + 60)
    assert restarted["status"] == "shadowing" and _record(case)["status"] == "shadowing"
    assert rewire(mine)["status"] == "rolled_back"
    monkeypatch.undo()
    monitor_shadow.shadow_stop(case.agent, case.repo, case.job_id, now=start + 120)
    assert rewire(mine) == {"status": "stopped", "parity": None, "rounds_compared": 0}
    assert rewire(other) == {"status": "not_started"}


# LLM: 生产一轮的调用由用例给出（命令、退出码、标准输出），其余与 _production_round 相同（原调度账本、真实索引形状）。
# 函数用途: 按给定调用模拟一轮生产，返回 (run_id, 结束时间)。
def _round_with_calls(case, start, calls):
    run = case.repo.reserve_manual_run(case.job_id, now=start - 2)
    claim = case.repo.claim_run(run["run_id"], lease_seconds=900, now=start - 1)
    case.repo.mark_run_running(run["run_id"], claim["claim_id"], now=start)
    _write_calls(case, run["run_id"], start, calls)
    case.repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=start + 97))
    return run["run_id"], start + 97


# LLM: 用户只说"改成工作流、先影子运行"时，模型只需给 job_id 和候选：一致性规格、逐步策略、切换后描述都有缺省。
#   自动固化形状的候选直接调用工作区原脚本；生产输出不是 JSON 时回放过不了脚本输出合同，这一轮判差异（切换后这一步会失败），
#   不能因为退路 block 给了中性输出就误判一致；输出合规的下一轮照常一致。两个渠道同一套断言。
# 函数用途: 验证 shadow_start 最小参数的缺省值，以及回放输出不合合同的轮次判为差异。
@pytest.mark.parametrize("channel", CHANNELS)
def test_minimal_shadow_start_defaults_and_unparseable_replay_diverges(tmp_path, channel):
    case = _case(tmp_path, channel)
    steps = (WorkflowStepSpec(step_id="scan", name="跑一轮", mode="deterministic_script", script_id="run_round"),
             WorkflowStepSpec(step_id="log", name="记日志", mode="deterministic_script", script_id="append_round_log",
                              inputs_map={"argv": ["done"]}))
    WorkflowStore(case.owner_home, workspace_root=tmp_path / "ws").save_workflow(WorkflowDefinition(
        AssetDescriptor(id="raw_flow", kind="workflow", name="原脚本工作流"), steps=steps))
    version = latest_version(case.owner_home, "workflow", "raw_flow")["version"]
    candidate = {"kind": "workflow", "id": "raw_flow", "version": version}
    case.agent._current_run_params = SimpleNamespace(request_id="turn-s6-min", task_id="",
                                                     task_attributes={"conversation_thread_id": case.thread_id})
    if channel == "feishu":
        from agent_py_agent.agent.conversation.host_actor import actor_from_scope

        case.agent._current_run_params.host_channel_actor = actor_from_scope(case.agent, SimpleNamespace(
            channel="feishu", channel_conversation_id="oc_s6", channel_user_id="ou_s6_job50"), case.thread_id, "turn-s6-min")
    tool = ScheduleTool(case.agent)
    started = tool.execute({"action": "shadow_start", "job_id": case.job_id, "candidate": candidate})
    assert started.ok, started.output
    record = _record(case)
    assert record["parity"] == {"effect_scripts": [
        {"label": "scan", "script_id": "run_round", "production_paths": [], "compare_args": True},
        {"label": "log", "script_id": "append_round_log", "production_paths": [], "compare_args": True}], "facts": []}
    assert {step: policy["policy"] for step, policy in record["step_policies"].items()} == {"scan": "replay", "log": "replay"}
    assert all(policy["fallback"] == "block" and policy["accept_exit_codes"] == [0]
               for policy in record["step_policies"].values())
    assert f"执行工作流 raw_flow v{version}" in record["description_after_switch"]
    assert json.loads(tool.execute({"action": "shadow_stop", "job_id": case.job_id}).output)["shadow"]["status"] == "stopped"

    monitor_shadow.shadow_start(case.agent, case.repo, case.job_id, {"candidate": candidate}, now=BASE)
    log_call = ("bash append_round_log.sh done", 0, '{"logged": true}')
    first, ended = _round_with_calls(case, BASE + 600, [("bash run_round.sh", 0, "本轮候选 0 条"), log_call])
    _tick(case, ended + 60)
    record = _record(case)
    assert record["rounds"][-1]["run_id"] == first and record["status"] == "diverged", record["rounds"][-1]
    assert record["last_divergence"]["diff"] == "scan：回放的生产输出不符合脚本输出合同（例如不是 JSON），切换后这一步会失败"
    second, ended = _round_with_calls(case, BASE + 600 + ROUND_SECONDS, [("bash run_round.sh", 0, '{"candidates": 0}'), log_call])
    _tick(case, ended + 60)
    record = _record(case)
    assert record["rounds"][-1]["run_id"] == second and record["rounds"][-1]["outcome"] == "matched", record["rounds"][-1]
    assert record["status"] == "shadowing" and record["counters"]["consecutive_matched"] == 1
    assert not list(tmp_path.rglob("ROUND_LOG"))


# LLM: 用户只说"把 job50 改成工作流、先影子运行"、不给工作流 ID 时，模型只传 job_id：宿主用 S5 给该监控自动生成的工作流——
#   只有草稿时按候选里的描述发布一次（草稿删除、版本 1、描述写入），之后再开始不重复发布；workflows list 先列出草稿与
#   来源监控、发布后不再列；没有自动生成工作流的监控返回可修正的错误。两个渠道同一套断言。
# 函数用途: 验证 shadow_start 省略 candidate 时自动找到并发布监控的工作流。
@pytest.mark.parametrize("channel", CHANNELS)
def test_shadow_start_without_candidate_publishes_and_uses_the_monitors_auto_workflow(tmp_path, channel):
    from agent_py_agent.agent.assets import asset_candidates
    from agent_py_agent.agent.assets.description_scope import (
        read_description_block as asset_description_block,
    )
    from agent_py_agent.agent.assets.revision_history import get_draft
    from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool

    case = _case(tmp_path, channel)
    flows = WorkflowsTool(case.owner_home, owner_id=case.home.owner_id)
    definition = WorkflowStore(case.owner_home, workspace_root=tmp_path / "ws").get_workflow("job50_flow").to_dict()
    definition["descriptor"] = {"id": "flow_auto50", "kind": "workflow", "name": "job50 自动工作流"}
    flows._save_lenient_draft(definition, "flow_auto50")
    text = "由 job50 重复的固定脚本步骤自动生成：扫描一轮、判定、写回真行、记一轮日志。"
    payload = {"evidence": {"fingerprint": "sha256:" + "a" * 64, "sequence": []},
               "proposal": {"asset_id": "flow_auto50", "description": text},
               "promoted_asset": {"kind": "workflow", "id": "flow_auto50", "version": "draft"},
               "rewire": {"status": "not_started"}, "uses": None, "blocked": None}
    with asset_candidates._writer(case.owner_home) as conn:
        conn.execute("INSERT INTO asset_candidates VALUES(?,?,?,?,?,?,?,?)",
                     (asset_candidates.candidate_id_of("workflow", case.job_id, "a" * 64), "workflow", case.job_id,
                      "a" * 64, "auto_promoted", BASE, BASE, json.dumps(payload)))
    listed = json.loads(flows.execute({"action": "list"}).output)
    assert [(row["workflow_id"], row["draft"], row["source_monitor"], row["base_version"]) for row in listed["drafts"]] == [
        ("flow_auto50", True, case.job_id, None)]
    assert "flow_auto50" not in {row["descriptor"]["id"] for row in listed["workflows"]}
    assert "drafts" not in json.loads(flows.execute({"action": "list", "lifecycle": "recycled"}).output)

    case.agent._current_run_params = SimpleNamespace(request_id="turn-s6-auto", task_id="",
                                                     task_attributes={"conversation_thread_id": case.thread_id})
    if channel == "feishu":
        from agent_py_agent.agent.conversation.host_actor import actor_from_scope

        case.agent._current_run_params.host_channel_actor = actor_from_scope(case.agent, SimpleNamespace(
            channel="feishu", channel_conversation_id="oc_s6", channel_user_id="ou_s6_job50"), case.thread_id, "turn-s6-auto")
    tool = ScheduleTool(case.agent)
    started = tool.execute({"action": "shadow_start", "job_id": case.job_id})
    assert started.ok, started.output
    assert json.loads(started.output)["shadow"]["candidate"] == {"kind": "workflow", "id": "flow_auto50", "version": 1}
    assert get_draft(case.owner_home, "workflow", "flow_auto50") is None
    assert latest_version(case.owner_home, "workflow", "flow_auto50")["version"] == 1
    assert description_view(asset_description_block(case.owner_home, "workflow", "flow_auto50"))["text"] == text
    after = json.loads(flows.execute({"action": "list"}).output)
    assert "drafts" not in after and "flow_auto50" in {row["descriptor"]["id"] for row in after["workflows"]}
    rewire = asset_candidates.list_candidates(case.owner_home, kind="workflow")["items"][0]["rewire"]
    assert rewire["status"] == "shadowing"

    assert json.loads(tool.execute({"action": "shadow_stop", "job_id": case.job_id}).output)["shadow"]["status"] == "stopped"
    again = tool.execute({"action": "shadow_start", "job_id": case.job_id})
    assert again.ok and json.loads(again.output)["shadow"]["candidate"]["version"] == 1
    assert latest_version(case.owner_home, "workflow", "flow_auto50")["version"] == 1

    other, _ = case.repo.create_job(SchedulerJobCreateRequest(
        name="另一个监控", prompt="巡检别的", thread_id=case.thread_id, source_request_id="s6-auto-other",
        creator={"channel": "feishu", "actor_id": "ou_s6_job50"} if channel == "feishu" else {"local": True},
        schedule={"kind": "every", "every_seconds": ROUND_SECONDS, "anchor_at": BASE - 600, "timezone": "UTC"},
        now=BASE - 600))
    missing = tool.execute({"action": "shadow_start", "job_id": other["job_id"]})
    assert missing.error_code == "SCHEDULER_SHADOW_INVALID" and "还没有自动生成的工作流" in missing.output


# LLM: 规则型监控与旧单任务同在一个账本里；只有一条规则的监控在 API 口径里也是"单任务"。
# 函数用途: 在用例会话上建一个规则型监控（给定规则编号），写入切换前描述，并把用例的监控换成它。
def _rule_monitor(case, channel, rule_ids):
    rules = [{"id": rule_id, "name": f"巡检 {rule_id}", "use_llm": True,
              "prompt": "按 ROUND_PROCEDURE.md 跑一轮：run_round.sh、判定、写回真行、记日志",
              "schedule": {"kind": "every", "every_seconds": ROUND_SECONDS, "anchor_at": BASE - 600, "timezone": "UTC"}}
             for rule_id in rule_ids]
    job, _ = case.repo.create_job(SchedulerJobCreateRequest(
        name="job50 规则版", prompt="", schedule={}, thread_id=case.thread_id, rules=rules, now=BASE - 600,
        creator={"channel": "feishu", "actor_id": "ou_s6_job50"} if channel == "feishu" else {"local": True},
        source_request_id=f"s6-rules-{len(rule_ids)}"))
    set_monitor_description(case.owner_home, job["job_id"], BEFORE, by_kind="agent", change_summary="建监控")
    case.job_id = job["job_id"]
    return case.repo.get_job(job["job_id"])


# LLM: 只有一条规则的监控（飞书 E2E 里模型自己建出的形状）照常影子运行：切换只改这条规则的执行方式（execution_target=候选、
#   use_llm=false、不带 tool），规则编号、提示词、计划与下一次运行时间不动；之后预约的运行带着工作流目标；回退恢复这条规则
#   原来的提示词执行。两个渠道同一套断言。
# 函数用途: 验证单规则监控的影子切换、运行目标与一步回退。
@pytest.mark.parametrize("channel", CHANNELS)
def test_single_rule_monitor_shadow_switches_and_rolls_back_the_rule(tmp_path, channel):
    case = _case(tmp_path, channel, switch_policy={"min_rounds": 2, "min_hours": 0})
    before = _rule_monitor(case, channel, ["round"])
    assert _start(case)["status"] == "shadowing"
    start = BASE + 600
    _, ended = _production_round(case, start, 1)
    _tick(case, ended + 60)
    _, ended = _production_round(case, start + ROUND_SECONDS, 1)
    pre_switch = case.repo.get_job(case.job_id)["rules"][0]
    _tick(case, ended + 60)
    record = _record(case)
    assert record["status"] == "switched" and record["counters"]["consecutive_matched"] == 2, record.get("reason")
    job = case.repo.get_job(case.job_id)
    rule = job["rules"][0]
    assert rule["execution_target"]["asset_id"] == "job50_flow" and rule["execution_target"]["pinned_version"] == case.version
    assert rule["use_llm"] is False and rule["tool"] is None and job.get("execution_target") is None
    assert {key: rule[key] for key in ("id", "prompt", "schedule", "enabled")} == {
        key: before["rules"][0][key] for key in ("id", "prompt", "schedule", "enabled")}
    assert rule["next_run_at"] == pre_switch["next_run_at"]
    assert monitor_logic_version(job) == record["switch"]["logic_version_after"]
    assert record["archive"]["job"]["rules"][0]["use_llm"] is True
    view = _description(case)
    assert view["text"] == AFTER and view["history"][-1]["summary"] == "影子运行达标后自动切换"
    # 切换后预约的运行按这条规则的工作流目标执行。
    assert case.repo.reserve_manual_run(case.job_id, now=ended + 600)["execution_target"]["asset_id"] == "job50_flow"
    rolled = monitor_shadow.shadow_rollback(case.agent, case.repo, case.job_id, now=ended + 7200)
    assert rolled["status"] == "rolled_back"
    rule = case.repo.get_job(case.job_id)["rules"][0]
    assert rule["execution_target"] is None and rule["use_llm"] is True and rule["tool"] is None
    assert rule["prompt"] == before["rules"][0]["prompt"]
    view = _description(case)
    assert view["text"] == BEFORE and view["history"][-1]["summary"] == "回退到切换前"


# LLM: 两条及以上规则仍不支持：工具返回 SCHEDULER_SHADOW_UNSUPPORTED，下一步提示不要为此另建或拆分监控（R1）；
#   单规则监控影子期间被加了第二条规则时停止影子（不切换），监控本身不动。两个渠道同一套断言。
# 函数用途: 验证多规则监控的拒绝与影子期间改成多规则时停止。
@pytest.mark.parametrize("channel", CHANNELS)
def test_multi_rule_monitor_refused_and_added_rule_stops_shadow(tmp_path, channel):
    case = _case(tmp_path, channel)
    _rule_monitor(case, channel, ["morning", "evening"])
    case.agent._current_run_params = SimpleNamespace(request_id="turn-s6-rules", task_id="",
                                                     task_attributes={"conversation_thread_id": case.thread_id})
    if channel == "feishu":
        from agent_py_agent.agent.conversation.host_actor import actor_from_scope

        case.agent._current_run_params.host_channel_actor = actor_from_scope(case.agent, SimpleNamespace(
            channel="feishu", channel_conversation_id="oc_s6", channel_user_id="ou_s6_job50"), case.thread_id, "turn-s6-rules")
    refused = ScheduleTool(case.agent).execute({"action": "shadow_start", "job_id": case.job_id,
                                                "candidate": case.params["candidate"]})
    assert not refused.ok and "SCHEDULER_SHADOW_UNSUPPORTED" in refused.output and "不要为此另建" in refused.output
    assert _record(case) is None
    job = _rule_monitor(case, channel, ["round"])
    assert _start(case)["status"] == "shadowing"
    rules = [{key: value for key, value in job["rules"][0].items() if key in (
        "id", "name", "use_llm", "prompt", "schedule")}, {"id": "report", "name": "日报", "use_llm": True, "prompt": "汇报",
        "schedule": {"kind": "every", "every_seconds": 86400, "anchor_at": BASE, "timezone": "UTC"}}]
    case.repo.update_job(case.job_id, patch={"rules": rules}, expected_version=job["version"],
                         asset_change=MonitorAssetChange(description=BEFORE + "另加日报。", require_description=True,
                                                         by_kind="agent", change_summary="加日报规则"))
    # 加规则后的第一轮（多规则的手动运行要给准确规则编号）结束，下一拍影子停止。
    run = case.repo.reserve_manual_run(case.job_id, rule_id="round", now=BASE + 598)
    claim = case.repo.claim_run(run["run_id"], lease_seconds=900, now=BASE + 599)
    case.repo.mark_run_running(run["run_id"], claim["claim_id"], now=BASE + 600)
    _write_calls(case, run["run_id"], BASE + 600, [("bash run_round.sh", 0, '{"candidates": 0}')])
    case.repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="done", now=BASE + 697))
    assert _tick(case, BASE + 757)["shadows"][case.job_id] == "stopped"
    record = _record(case)
    assert record["status"] == "stopped" and record["reason"] == "监控已改成多规则，影子切换不支持多规则"
    assert all(rule["execution_target"] is None for rule in case.repo.get_job(case.job_id)["rules"])
