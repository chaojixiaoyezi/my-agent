"""保留终态监控、技能、脚本、运行摘要和已经审核的候选。"""

import json
import os
from dataclasses import replace

from agent_py_agent.agent.assets import usage_store
from agent_py_agent.agent.assets.descriptor import AssetDescriptor, RuntimeSummary
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.skill_adapter import list_owner_skill_descriptors
from agent_py_agent.agent.memory_store import candidates
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.workflows.run_summary_index import RunSummaryIndex

from .history import iso, moment, spread


# 函数用途: 用调度器自身的预约、领取、启动、结束和退役流程维护历史、计数及到期索引。
def monitors(base, owner, tasks, seed, count, now):
    source, = json.loads((seed / "data/scheduler/store.json").read_bytes())["jobs"].values()
    who = owner.identity
    repo = SchedulerRepository(owner.home_dir / "data/scheduler", owner_provider=who.provider,
                               owner_kind=who.owner_kind, owner_id=owner.owner_id, due_owner_id=who.owner_id,
                               due_index=SchedulerDueIndex(base.global_index_dir / "scheduler_due.sqlite3"))
    start = moment(now, 0, count)
    request = SchedulerJobCreateRequest(name=source["name"], prompt=source["prompt"], thread_id=tasks[0].thread,
                                        schedule=dict(source["schedule"], anchor_at=start), now=start)
    job, _ = repo.create_job(request)
    rows = []
    for i in range(count):
        at = moment(now, i, count) + 1
        run = repo.reserve_manual_run(job["job_id"], now=at)
        rid = run["run_id"]
        claim = repo.claim_run(rid, lease_seconds=60, now=at)
        repo.mark_run_running(rid, claim["claim_id"], now=at)
        end = repo.finish_run(rid, claim["claim_id"], SchedulerRunFinish(status="done", now=at + 1))
        facts = usage_store.round_facts(end)
        rows.append(usage_store.build_round_rows(facts, [], [], {}, None, now=at + 1))
    deleted = repo.delete_job(job["job_id"], expected_version=None, now=at + 2)
    if deleted["run_count"] != count or deleted["status"] != "deleted":
        raise ValueError(f"监控计数或终态有误 {owner.owner_id} {job['job_id']}")
    with usage_store.usage_connection(owner.home_dir) as db:
        usage_store.write_round_rows(db, rows)
        return db.execute("SELECT count(*) FROM usage_rounds WHERE status='done'").fetchone()[0]


# 函数用途: 从真实记忆复制作用域，使用每个来源任务独有的证据和观察键，通过原账本重建分页。
def memory(seed, home, tasks, count):
    prototype, = candidates.CandidateService(seed / "memory/candidates.jsonl").list()
    selected = spread(tasks, count)
    observations = [candidates.CandidateObservation(
        candidate_type=prototype.candidate_type, content=f"历史记录 {i} 由本次合成任务产生",
        subject_key=f"history.record.{i}", scope=prototype.scope, origin=prototype.origin,
        evidence_refs=({"kind": "request", "ref_id": task.key},), source_task_ids=(task.key,),
        observed_at=iso(task.stamp)) for i, task in enumerate(selected)]
    records, _ = candidates.merge_candidate_observations([], observations)
    finished = []
    for item, task in zip(records, selected, strict=True):
        closed = candidates._transition_candidate(item, "rejected", reviewer="history")
        at = iso(task.stamp)
        finished.append(replace(closed, created_at=at, updated_at=at, last_observed_at=at,
                                status_history=[dict(event, at=at) for event in closed.status_history]))
    service = candidates.CandidateService(home / "memory/candidates.jsonl")
    with candidates._quota_admission(service.quota_enforcer) as admission, service._locked_candidates():
        candidates._write_candidates_unlocked(service.path, finished, admission=admission)
    return candidates.read_manifest(service.path)["count"]


# 函数用途: 由产品扫描新技能，写入脚本和按代次统计的摘要，再发布使用账的真实镜像水位。
def assets(owner, tasks, plan):
    home = owner.home_dir
    skills = []
    for i, task in enumerate(spread(tasks, plan["skills"])):
        name = f"history-skill-{i:04d}"
        path = home / "workspace/.agents/skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: 核对第 {i} 组历史记录\n---\n核对时间及来源。\n",
                        encoding="utf-8")
        os.utime(path, (task.stamp, task.stamp))
        skills.append(name)
    available = {item["id"] for item in list_owner_skill_descriptors(home)}
    scripts = ScriptStore(home)
    index = RunSummaryIndex(home)
    for i in range(plan["scripts"]):
        key = f"history-script-{i:04d}"
        new = scripts.save_script(AssetDescriptor(key, "script", f"核对记录 {i}", owner_id=owner.owner_id),
                                  "print('history')\n")
        records = [{"run_id": t.key, "run_at": iso(t.stamp), "duration_ms": 1, "status": "done", "last_error": ""}
                   for t in tasks[i::plan["scripts"]]]
        index.ingest("script", key, RuntimeSummary(), new["metadata"], records)
    with usage_store.usage_connection(home) as db:
        mirrored = usage_store.mirror_runner_runs(db, limit=len(tasks))
        if mirrored["copied"] != len(tasks):
            raise ValueError(f"脚本使用镜像缺失 {home}，已有 {mirrored['copied']} 行")
    return {"skills": len(available.intersection(skills)), "scripts": len(scripts.list_scripts())}
