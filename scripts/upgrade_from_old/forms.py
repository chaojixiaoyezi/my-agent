"""按旧盘原始路径与行号对齐两代键集。只打开约定的业务目录和停服副本。"""

import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from lab import PEOPLE, owner, save

from agent_py_agent.agent.user_space import kept_files

WORK = "workspace/runtime/workspaces/*/"
CONV = WORK + "conversations/"
GW = "workspace/runtime/services/gateway/"
RECORDS = {
    "message": CONV + "messages/*.jsonl",
    "message_manifest": CONV + "messages/*.manifest.json",
    "message_page": CONV + "messages/archive/*/*.jsonl",
    "message_offsets": CONV + "messages/archive/*/index/*.json",
    "model_usage": CONV + "model_usage/*.jsonl",
    "observation": CONV + "observations/*.jsonl",
    "observation_acks": WORK + ".conversations-observation-acks.jsonl",
    "guidance": CONV + "guidance/*.jsonl",
    "guidance_delivered": CONV + ".guidance-delivered.jsonl",
    "task": CONV + "tasks/*.json",
    "task_history": CONV + "threads/task_history/*/index.json",
    "task_page": CONV + "threads/task_history/*/pages/*.json",
    "goal": CONV + "goals/*.json",
    "transcript_event": CONV + "agent_transcript_events/*.jsonl",
    "display_page": CONV + "display_archives/*/[0-9]*.json",
    "display_manifest": CONV + "display_archives/*/manifest.json",
    "helper_task": WORK + "subagents/subagent-*/task.json",
    "helper_run": WORK + "subagents/subagent-*/run.json",
    "helper_events": WORK + "subagents/daily/*/events.jsonl",
    "control": GW + "control_operations/*.json",
    "turn_receipt": GW + "input_receipts/by_turn/*/*.json",
    "gateway_ledger": GW + "gateway_requests.jsonl",
    "gateway_segment": GW + "history_segments/*.jsonl",
    "gateway_state": GW + "gateway_state.json",
    "gateway_heartbeat": GW + "gateway_heartbeat.json",
    "gateway_cursor": GW + "projection_state/terminal_cursor.json",
    "scheduler": "data/scheduler/store.json",
    "scheduler_preimage": "data/scheduler/store.preimage.json",
    "run_history": "data/scheduler/history.jsonl",
    "outbound": "data/outbound_messages/*.json",
    "memory": "memory/long_term/memory.jsonl",
    "memory_op": "memory/ops.jsonl",
    "memory_candidate": "memory/candidates.jsonl.records/*.json",
    "memory_state": "memory/curator/state.json",
    "condense": "memory/curator/pending_condense.json",
    "compact": "compact/conversations/*.jsonl",
    "compact_state": "compact/conversations/*.meta.json",
    "checkpoint": "compact/archive/*/*.checkpoint.json",
    "compact_evidence": "compact/evidence/*/*.json",
    "tool_output": "blobs/tool_outputs/*.json",
    "tool_usage": "data/telemetry/tool_calls.jsonl",
    "task_calls": "data/telemetry/task_calls/*.json",
    "task_round": "data/telemetry/task_calls/*.rounds.jsonl",
    "task_segment": "data/telemetry/task_calls_segments/*.jsonl",
    "previous_run": "memory_archive/.runtime_facts.latest-run-intent.json",
    "progress": "memory_archive/task_progress/*/progress.json",
    "helper_state": "agents/subagent-*/state.json",
    "helper_refs": "agents/subagent-*/refs.json",
    "decision": "data/decision/reach_counts.json",
    "work_state": "runs/*/*/work/state.json",
    "work_timeline": "runs/*/*/work/timeline.jsonl",
    "work_root": "runs/*/*/work/run_workspace.json",
    "artifact": "runs/*/*/data/artifacts/registry.jsonl",
    "work_manifest": "runs/*/*/work/refs/artifacts/manifest.json",
    "work_output": "runs/*/*/work/agents/*/output.json",
    "helper_canonical": "runs/*/*/work/agents/*/canonical_state.json",
    "helper_checkpoint": "runs/*/*/work/agents/*/checkpoint.json",
    "helper_ledger": "runs/*/*/work/agents/*/projection_ledger.jsonl",
    "helper_timeline": "runs/*/*/work/agents/*/timeline.jsonl",
    "helper_result": "runs/*/*/work/agents/*/runner_result.json",
    "quota_ledger": ".owner-quota-ledger.json",
    "audit_log": "audit_log.jsonl",
    "maintenance": "data/maintenance.json",
    "migration": "data/storage-migration/manifest.json",
    "migration_cursor": "data/storage-migration/checkpoint.json",
    "retention_cursor": "data/retention_scan_cursor.json",
    **{name: name + ".json" for name in (
        "permissions", "quota", "retention", "memory_policy", "skill_policy", "tool_policy", "group_authorization",
    )},
}
DATABASES = {
    "runtime": "runtime.db",
    "thread_index": CONV + ".threads-thread-list.sqlite3",
    "message_dedupe": CONV + "messages/.*.dedupe.sqlite3",
    "usage_index": CONV + "model_usage/.*usage.sqlite3",
    "usage_sources": CONV + ".model_usage_sources/sources.sqlite3",
    "observation_index": WORK + ".conversations-observations.sqlite3",
    "learning_pending": CONV + ".session_tasks-learning-pending.sqlite3",
    "session_task_list": CONV + ".session_tasks-session_task-list.sqlite3",
    "background_list": CONV + ".threads-background_agents_v2-list.sqlite3",
    "reply_obligations": CONV + "guidance_reply_obligations.sqlite3",
    "guidance_index": CONV + ".guidance-pending.sqlite3",
    "delivery_index": "data/channel-delivery/pending.sqlite3",
    "wake_locator": CONV + "wake_queue/task_responsibility.sqlite3",
    "gateway_history": CONV + ".gateway-history.sqlite3",
    "gateway_index": GW + "history_index.sqlite3",
    "tokens": "memory_archive/tokens/*.sqlite3",
    "task_calls": "data/telemetry/task_calls.sqlite3",
    "assets": "data/asset_run_summary.sqlite3",
    "recovery_index": GW + "projection_state/recovery_pending.sqlite3",
    "ready_index": GW + "request-ready.sqlite3",
    "segments": GW + "archive/terminal-segments.sqlite3",
    "scheduler_history": "data/scheduler/history.index.sqlite3",
    "scheduler_history_v2": "data/scheduler/history.index.v2.sqlite3",
    "claim_clock": "data/scheduler/claim_clock.sqlite3",
}


def database(path, scratch):
    # 不在录好的盘上创建共享内存，也不丢掉尚未合入主文件的 WAL。
    with tempfile.TemporaryDirectory(dir=scratch) as folder:
        local = Path(folder) / path.name
        shutil.copyfile(path, local)
        wal = path.with_name(path.name + "-wal")
        if wal.is_file():
            shutil.copyfile(wal, local.with_name(wal.name))
        with closing(sqlite3.connect(local.as_uri() + "?mode=ro", uri=True)) as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            keys = [table + "." + col for (table,) in tables
                    for (col,) in db.execute("SELECT name FROM pragma_table_info(?)", (table,))]
            return {"keys": keys, "v": {"user_version": db.execute("PRAGMA user_version").fetchone()[0]}}


def shape(row):
    if not isinstance(row, dict):
        return {"keys": [type(row).__name__], "v": {}}
    versions = {k: row[k] for k in ("schema_version", "format_version", "schema", "display_derivation_version")
                if k in row and type(row[k]) in (int, str)}
    return {"keys": sorted(row), "v": versions}


def records(path):
    if path.suffix == ".jsonl":
        with path.open("rb") as stream:
            for n, line in enumerate(stream, 1):
                if line.strip():
                    yield n, json.loads(line)
    else:
        yield 0, json.loads(path.read_bytes())


def collect(home, workspaces, scratch, shapes):
    inventory = defaultdict(dict)

    def note(kind, path, position, form):
        key = str(path.relative_to(home))
        for old, new in workspaces.values():
            key = key.replace("/" + old + "/", "/" + new + "/")
        signature = hashlib.sha256(json.dumps(form, sort_keys=True).encode()).hexdigest()
        shapes[signature] = form
        inventory[kind][key + "#" + str(position)] = signature

    def file(kind, path):
        for n, row in records(path):
            note(kind, path, n, shape(row))
            if kind == "scheduler":
                for key, job in row["jobs"].items():
                    note("job", path, key, shape(job))
                for key, run in row["runs"].items():
                    note("live_run", path, key, shape(run))
            if kind == "gateway_request_terminal":
                for key in ("terminal_response", "capability_closeout", "conversation_claim"):
                    if key in row:
                        note(key, path, n, shape(row[key]))

    for who in PEOPLE:
        root = owner(home, who).home_dir
        for name, family in kept_files.FAMILIES.items():
            if family.scope == "gateway" and who != "main":
                continue
            base = root / GW if family.scope == "gateway" else root
            for _, path in kept_files._scan_family_legacy_files(base, family):
                file(name, path)
        for name, pattern in RECORDS.items():
            for path in root.glob(pattern):
                file(name, path)
        for name, pattern in DATABASES.items():
            for path in root.glob(pattern):
                note("db_" + name, path, 0, database(path, scratch))
        for pattern in ("*/bg-*.json", "*/finished/bg-*.json"):
            for path in (root.parent / ".my-agent-runtime/process_sessions").glob(pattern):
                file("background", path)
    return inventory


def report(lab, pure):
    workspaces = json.loads((lab / "relocated.json").read_bytes())["workspaces"]
    shapes = {}
    origin, normal, crash, fresh, killed = [
        collect(path, workspaces, lab / "tmp", shapes)
        for path in (lab / "origin", lab / "normal", lab / "crash", pure / "normal", pure / "crash")
    ]
    summary = {}
    for kind in sorted(set(origin) | set(normal) | set(crash) | set(fresh) | set(killed)):
        legacy = origin[kind]
        current = normal[kind] | crash[kind]
        written = fresh[kind] | killed[kind]
        changed = {k: sig for k, sig in current.items() if k in legacy and legacy[k] != sig}
        added = {k: sig for k, sig in current.items() if k not in legacy}
        same = {k: sig for k, sig in current.items() if legacy.get(k) == sig}
        new_shapes = set(written.values()) | set(added.values()) | set(changed.values())
        old_only = {k: sig for k, sig in same.items() if sig not in new_shapes}
        summary[kind] = {
            "normal": len(normal[kind]), "crash": len(crash[kind]), "same": len(same), "changed": len(changed),
            "added": len(added), "unmatched": len(old_only), "pure": len(written),
            "old_forms": Counter(legacy.values()), "current_forms": Counter(current.values()),
            "pure_forms": Counter(written.values()), "distinct": Counter(old_only.values()),
            "example": next(iter(old_only), None),
        }
    save(lab / "forms.json", {"summary": summary, "shapes": shapes})


if __name__ == "__main__":
    report(Path(sys.argv[1]), Path(sys.argv[2]))
