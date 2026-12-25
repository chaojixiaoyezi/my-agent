"""在各自代码树中读取已停服副本，另从回环服务记录模型真正收到的消息。"""

import dataclasses
import gzip
import hashlib
import json
import signal
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path

from lab import PEOPLE, TAG, Lab, owner, save

from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
from agent_py_agent.agent.capability.skills import parse_skill_file
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_store.jsonl import read_memory_records_from_path
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.subagents.services.persistence.service import load_subagent_task
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.agent.user_space.approval_mode import read_permission_state
from agent_py_agent.agent.user_space.group_authorization import read_group_authorization
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner


def encode(item):
    if isinstance(item, Path):
        return str(item)
    if hasattr(item, "to_dict"):
        return item.to_dict()
    return dataclasses.asdict(item)


def plain(data):
    return json.loads(json.dumps(data, ensure_ascii=False, default=encode))


def digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, default=encode).encode()).hexdigest()


def filenames(directory):
    if find_spec("agent_py_agent.agent.user_space.kept_files"):
        from agent_py_agent.agent.user_space import kept_files

        if kept_files.active_dir(directory):
            return {
                leaf: json.loads(body)
                for leaf, _, _, body in kept_files.list_entries(directory, "*.json", include_body=True)
            }
    return {p.name: json.loads(p.read_bytes()) for p in directory.glob("*.json")}


def deliveries(root):
    service = GatewayReplyDeliveryStore(root)
    sent = {}
    for leaf, receipt in filenames(root / "sent").items():
        stable = receipt["request_id"]
        sent[leaf] = service.terminal_receipt(stable)
        if sent[leaf] is None:
            raise ValueError((leaf, stable))
    pending_by_name = {leaf: service._read_pending(root / "pending" / leaf) for leaf in filenames(root / "pending")}
    return {"pending": service.pending(), "by_name": pending_by_name, "sent": sent}


def scheduler(oh):
    return SchedulerRepository(
        oh.home_dir / "data/scheduler",
        owner_provider=oh.identity.provider,
        owner_kind=oh.identity.owner_kind,
        owner_id=oh.owner_id,
        default_timezone="UTC",
    )


def journal(repo):
    # 复制会使按文件身份建的索引暂不可用，规范日志独立用本版解析器逐条校验。
    rows = []
    with repo.history_path.open("rb") as stream:
        for n, line in enumerate(stream, 1):
            parsed, error = repo._parse_run(json.loads(line), terminal=True)
            if error:
                raise ValueError((repo.history_path, n, error))
            rows.append(parsed)
    return rows


def inventory(home, who):
    oh = owner(home, who)
    root = oh.home_dir
    paths = home_paths_with_owner(home_paths(home), oh)
    errors = {}

    def checked(name, result):
        value, problems = result
        if problems:
            errors[name] = problems
        return value

    (work,) = [f for f in (root / "workspace/runtime/workspaces").iterdir() if f.is_dir()]
    store = ConversationStore(work / "conversations", initialize=False)
    used = defaultdict(Counter)
    threads = {}
    listed = checked("threads", store.threads.list_report(limit=1000))
    for t in checked("full_threads", store.threads.list_report(limit=0)):
        tid = t.thread_id
        hashes = []
        issues = store.messages.visit_all_report(tid, lambda msg: hashes.append(digest(msg)))
        if issues:
            errors[tid + "/messages"] = issues
        events = checked(tid + "/usage", store.model_usage.events_report(tid))
        for e in events:
            day = datetime.fromtimestamp(e.created_at, tz=timezone.utc).date().isoformat()
            used[day].update(
                {
                    k: e.model_calls[k]
                    for k in (
                        "accounted_input_tokens",
                        "output_tokens",
                        "total_tokens",
                        "physical_model_attempt_count",
                        "provider_usage_call_count",
                        "logical_model_turn_count",
                    )
                    if k in e.model_calls
                }
            )
        threads[tid] = dict(
            title=t.title,
            count=len(hashes),
            messages=hashes,
            usage=events,
            goals=checked(tid + "/goals", store.goals.list_report(tid)),
            tasks=checked(tid + "/tasks", store.tasks.list_report(tid)),
        )
    helpers = {}
    sub = work / "subagents"
    for folder in sub.glob("subagent-*"):
        if folder.is_dir():
            helpers[folder.name] = load_subagent_task(sub, folder.name)
    process = ProcessSessionStore(process_session_store_root(root, root))
    bg = {r["session_id"]: r for r in checked("process", process.list_records())}
    for path in (process.root / "finished").glob("bg-*.json"):
        bg[path.stem] = process.load(path.stem).record
    repo = scheduler(oh)
    jobs = checked("jobs", repo.list_jobs())
    history = checked("history", repo.history(limit=200))
    active = checked("active", repo.active_runs_by_job())
    files = {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for pattern in ("*.txt", "*.py", "media/input/*", "scripts/*/*.py", "skills/*/SKILL.md")
        for p in root.glob(pattern)
        if p.is_file()
    }
    return plain(
        dict(
            threads=threads,
            order=[t.thread_id for t in listed],
            full_order=list(threads),
            helpers=helpers,
            jobs=jobs,
            history=history,
            journal=journal(repo),
            active=active,
            background=bg,
            files=files,
            usage=dict(used),
            deliveries=deliveries(root / "data/channel-delivery"),
            permission=read_permission_state(paths),
            group=read_group_authorization(paths)[1] if who == "oc_club" else None,
            skills=[parse_skill_file(p) for p in sorted(root.glob("skills/*/SKILL.md"))],
            memory=read_memory_records_from_path(root / "memory/long_term/memory.jsonl"),
            errors=errors,
        )
    )


def collect(root, label):
    data = {}
    for who in PEOPLE:
        row = inventory(root / "data", who)
        print(
            who,
            len(row["threads"]),
            sum(t["count"] for t in row["threads"].values()),
            len(row["jobs"]),
            len(row["history"]),
            len(row["skills"]),
            len(row["memory"]),
            [v["status"] for v in row["background"].values()],
            list(row["errors"]),
            flush=True,
        )
        data[who] = row
    save(root / (label + ".json"), data)


def ask_all(lab, label):
    requests = {}
    for who in PEOPLE:
        try:
            requests[who] = lab.submit(who, who + "-verify")
        except AssertionError as exc:
            print(who, str(exc)[:200])

    def received(who):
        try:
            return who, lab.result(who, requests[who], timeout=85)
        except AssertionError as exc:
            return who, {"timeout": str(exc)}

    with ThreadPoolExecutor(max_workers=len(PEOPLE)) as pool:
        results = dict(pool.map(received, requests))
    evidence = {}
    for who in PEOPLE:
        calls = []
        for row in lab.calls:
            if row["tag"] != who + "-verify":
                continue
            with gzip.open(lab.root / "calls" / (row["id"] + ".json.gz")) as stream:
                messages = json.load(stream)
            tags = TAG.findall(json.dumps(messages, ensure_ascii=False))
            calls.append({"id": row["id"], "tags": tags, "messages": messages})
        evidence[who] = dict(request=requests.get(who), result=results.get(who), calls=calls)
        print(who, len(calls), [v["tags"][-10:] for v in calls], results.get(who, {}).get("status"), flush=True)
    save(lab.root / (label + "-next.json"), evidence)


if __name__ == "__main__":
    from record import limit

    signal.signal(signal.SIGALRM, limit)
    signal.alarm(540)
    root = Path(sys.argv[1])
    label = sys.argv[2]
    if len(sys.argv) == 3:
        collect(root, label)
    else:
        if len(sys.argv) == 5:
            collect(root, label)
        lab = Lab(root, int(sys.argv[3]))
        with lab.peers():
            lab.start()
            ask_all(lab, label)
            assert lab.stop() == 0
