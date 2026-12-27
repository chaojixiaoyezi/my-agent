"""保留终态监控、技能、脚本、运行摘要和已经审核的候选。"""

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from agent_py_agent.agent.assets import usage_store
from agent_py_agent.agent.assets.descriptor import AssetDescriptor, RuntimeSummary
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.skill_adapter import list_owner_skill_descriptors
from agent_py_agent.agent.common.json_io import write_private_text_file_atomic
from agent_py_agent.agent.memory_store import candidates, retention_scan
from agent_py_agent.agent.scheduler import watchdog
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.monitor_state import record_run_start
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
    _reserved_run,
    _terminal_run_payload,
    compute_next_run,
)
from agent_py_agent.agent.user_space import context_bundle
from agent_py_agent.agent.user_space.runtime_paths import _workspace_scope_id
from agent_py_agent.agent.workflows.run_summary_index import RunSummaryIndex

from .history import digest, iso, moment, spread


def workspaces(base, layout, count):
    home = base.owner_home_dir
    root = base.owner_workspace_dir / "runtime/workspaces"
    # 现版首问把审计放到用户目录，旧工作区还留下自己的 audit 目录。
    for i in range(count):
        project = home if i == 0 else home / "workspace" / f"project-{i:04d}"
        folder = root / _workspace_scope_id(project)
        for relative in layout | {Path("audit")}:
            (folder / relative).mkdir(parents=True, exist_ok=True)
    roots = retention_scan._conversation_roots(base, ())
    return sum(path.parent.parent == root for path in roots)


def snapshots(base, count, now, files):
    """旧版单独存放的 Markdown 仍走原渲染器及私有文件锁，避免触发现版 JSON 入库。"""
    home = base.owner_home_dir
    start = datetime.fromtimestamp(now).date() - timedelta(days=30)
    root = home / "memory_archive/snapshots/context_bundles"
    names = set()
    for i in range(count):
        day = start + timedelta(days=i % 30)
        folder = root / day.isoformat()
        if i < 30:
            folder.mkdir(parents=True)
        stamp = datetime.combine(day, datetime.min.time()).timestamp() + 3600 + (i // 30) * 60
        key = "gwreq-msg-" + digest("snapshot", i, 32)
        request = context_bundle.MainContextBundleRequest(
            home, base, "请确认", request_id=key, run_id=key, task_id=key, created_at=iso(stamp), save=False)
        bundle = context_bundle.build_main_context_bundle(request).bundle
        path = folder / (context_bundle._bundle_stem(request) + ".md")
        text = context_bundle.render_markdown_bundle(bundle, json_path=str(path.with_suffix(".json")))
        names.add(path)
        lock = path.with_suffix(".md.lock")
        if i == 0:
            context_bundle.write_private_text_file_if_changed(path, text, ensure_parent_private=False)
            os.utime(path, (stamp, stamp))
            os.utime(lock, (stamp, stamp))
            if context_bundle.read_context_bundle_markdown(path) != text or lock.read_bytes():
                raise ValueError(f"产品读回的旧上下文快照或锁不符 {path}")
        else:
            files.text(path, text, stamp)
            files.text(lock, "", stamp)
    return len(names)


def finished_rounds(repo, job, count, now):
    """先完整跑一轮取得执行身份，其余旧轮次用调度器的终态事务按批发布。"""
    at = moment(now, 0, count) + 1
    job_id = job["job_id"]
    rid = repo.reserve_manual_run(job_id, now=at)["run_id"]
    claim = repo.claim_run(rid, lease_seconds=60, now=at)
    repo.mark_run_running(rid, claim["claim_id"], now=at)
    result = SchedulerRunFinish(status="done", now=at + 1)
    first = repo.finish_run(rid, claim["claim_id"], result)
    delay = first["dispatch_after"] - first["scheduled_for"]
    runner = {key: first[key] for key in ("runner_host", "runner_pid", "runner_start_time", "claim_epoch")}
    yield first
    for offset in range(1, count, 256):
        with repo._mutation_scope() as (store, admission):
            rows = []
            for i in range(offset, min(offset + 256, count)):
                at = moment(now, i, count) + 1
                job = store["jobs"][job_id]
                run = _reserved_run(job, trigger="manual", scheduled_for=at, dispatch_after=at + delay, now=at)
                record_run_start(repo, store, run, at)
                run.update(runner, status="running", claimed_at=at, started_at=at,
                           watchdog=watchdog.start_watch(job, run, at, compute_next_run))
                end = _terminal_run_payload(run, replace(result, now=at + 1), now=at + 1)
                repo._record_terminal_unlocked(store, run, end, now=at + 1)
                rows.append(end)
            published = repo._write_store_unlocked(store, admission, history_records=rows)
        yield from published


def monitors(base, owner, tasks, seed, plan, now):
    source, = json.loads((seed / "data/scheduler/store.json").read_bytes())["jobs"].values()
    who = owner.identity
    repo = SchedulerRepository(owner.home_dir / "data/scheduler", owner_provider=who.provider,
                               owner_kind=who.owner_kind, owner_id=owner.owner_id, due_owner_id=who.owner_id,
                               due_index=SchedulerDueIndex(base.global_index_dir / "scheduler_due.sqlite3"))
    pending = plan["pending_monitor_rounds"]
    count = plan["finished_monitor_rounds"] + pending
    start = moment(now, 0, count)
    request = SchedulerJobCreateRequest(name=source["name"], prompt=source["prompt"], thread_id=tasks[0].thread,
                                        schedule=dict(source["schedule"], anchor_at=start), now=start)
    job, _ = repo.create_job(request)
    rows = [usage_store.round_facts(end) for end in finished_rounds(repo, job, count, now)]
    deleted = repo.delete_job(job["job_id"], expected_version=None, now=rows[-1]["ended_at"] + 1)
    if len(rows) != count or deleted["run_count"] != count or deleted["status"] != "deleted":
        raise ValueError(f"监控 {owner.owner_id} {job['job_id']} 应有 {count} 轮且已退役，"
                         f"实际历史 {len(rows)} 行，开工 {deleted['run_count']} 轮，状态 {deleted['status']}")
    with usage_store.usage_connection(owner.home_dir) as db:
        built = []
        for i, facts in enumerate(rows):
            at = facts["ended_at"]
            partial = i >= count - pending
            if partial:
                usage_store._insert_pending(db, facts, now=at)
                usage_store._save_state(db, "lookup_retry:" + facts["run_id"],
                                        {"reason": "incomplete_sources", "observations": []})
            built.append(usage_store.build_round_rows(facts, [], None, now=at,
                                                      coverage="pending" if partial else None))
        usage_store.write_round_rows(db, built)
    with usage_store.readonly_usage_connection(owner.home_dir, table="usage_rounds") as db:
        done = db.execute("SELECT count(*) FROM usage_rounds WHERE status='done' AND coverage!='pending'").fetchone()[0]
        partial = db.execute("SELECT count(*) FROM usage_rounds r JOIN usage_state s ON s.key='lookup_retry:'||r.run_id "
                             "WHERE r.status='done' AND r.coverage='pending' "
                             "AND json_extract(s.payload,'$.reason')='incomplete_sources'").fetchone()[0]
    return {"finished_monitor_rounds": done, "pending_monitor_rounds": partial}


# 函数用途: 从真实记忆复制作用域，使用每个来源任务独有的证据和观察键，通过原账本重建分页。
def memory(seed, home, tasks, count, files):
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
    # 目标是空账本，事务规划已给出全部不可变节点和唯一的头。解包后再沿索引读回正文。
    path = home / "memory/candidates.jsonl"
    changes = candidates.candidate_incremental_plan(path, finished)
    write_private_text_file_atomic(path, changes.pop(path))
    for part, text in changes.items():
        files.text(part, text, files.latest)
    return candidates.read_manifest(path)["count"]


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
