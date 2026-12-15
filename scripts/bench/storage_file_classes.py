"""S1–S4 的物理文件分组。只返回词表常量，不输出任意路径分量或用户标识。"""
from __future__ import annotations

import re

LOCAL, USER, GROUP, GATEWAY = "local/main", "feishu/users", "feishu/groups", "gateway"
KINDS = (LOCAL, USER, GROUP, GATEWAY, "local/users", "other/providers")
_DB = re.compile(r"\.(db|sqlite3?)(-wal|-shm|-journal)?$")
_LOCK = (".lock", ".wlock", ".guard")

# S1 代号是主键；交界行 X1–X16 分别对应 S2、S3 的同一批文件，不重复计。
_ROOT = {
    "runtime.db": "01.runtime",
    ".memory_archive.permissions-verified.json": "M3.archive_permissions",
    ".owner-quota-ledger.json": "J1.quota",
    ".owner-quota": "J1.quota",
    ".asset-batch": "X15.asset_batch",
    ".sessions-session-list.sqlite3": "S2.session_list",
    "audit_log.jsonl": "H0b.audit_log",
}
_DATA = {
    "scheduler/history.index.v2.sqlite3": "03.scheduler_index",
    "scheduler/history.jsonl": "H1.scheduler_history",
    "scheduler/archive": "H1.scheduler_history",
    "scheduler/store": "H2.scheduler_store",
    "telemetry/task_calls.sqlite3": "04.task_calls",
    "telemetry/.telemetry": "04.task_calls",
    "telemetry/task_calls_segments": "H3.task_calls_segments",
    "telemetry/task_calls": "H4.task_calls",
    "decision/reach_counts": "J2.reach_counts",
    "maintenance.json": "J3.maintenance",
    "retention_scan_cursor": "J4.retention_cursor",
    "retired_business/v1/receipt": "J5.retired_receipt",
    "retired_business/v1/records": "H0c.retired_records",
    "retired_business/v1/quarantine": "H0d.retired_quarantine",
    "storage-migration/manifest": "J8.migration_manifest",
    "storage-migration/checkpoint": "J9.migration_checkpoint",
    "storage-migration/runner": "J10.migration_runner",
    "storage-migration/migration-idle": "J11.migration_idle",
    "storage-migration/upgrade-idle": "J12.upgrade_idle",
    "workflow_runs": "W01.workflow_runs",
    "asset_run_summary": "W06.asset_run_summary",
    "channel-delivery/pending.sqlite3": "D03.delivery_index",
    "channel-delivery/pending": "D01.delivery_pending",
    "channel-delivery/sent": "D04.delivery_sent",
    "scheduler": "S4.scheduler",
    "alert_topic_anchors": "S4.alert_anchors",
    "asset_evolution": "S3.asset_evolution",
    "retention": "S3.retention",
}
_CONVERSATIONS = {
    ".gateway-history": "08.gateway_history",
    ".guidance-pending": "09.guidance_pending",
    ".model_usage_sources/sources": "10.usage_sources",
    ".session_tasks-learning-pending": "11.learning_pending",
    ".session_tasks-session_task-list": "12.session_task_list",
    ".threads-thread-list": "13.thread_list",
    "model_usage/.owner-usage-index": "15.owner_usage",
    "wake_queue/task_responsibility": "16.task_responsibility",
    "background_claims": "X1.background_claims",
    "channel_bindings": "X2.channel_bindings",
    "user_latest_threads": "X3.user_latest_threads",
    "threads/task_history": "S2.task_history",
    "threads": "X4.threads",
    "guidance_turn_index": "X5.guidance_turn_index",
    "tasks": "X6.tasks",
    "messages/archive": "S2.message_archive",
    "messages": "X7.messages",
    "model_usage/archive": "S2.usage_archive",
    "model_usage": "X8.model_usage",
    "display_archives": "S2.display_archives",
    ".display_archives": "S2.display_archives",
    "wake_queue": "S2.wake_queue",
    "session_tasks": "S2.session_tasks",
    "guidance": "S2.guidance",
    "observations": "S2.observations",
    "message_repairs": "S2.message_repairs",
}
_SUB = {
    ".run-index-maintenance": "A09.run_maintenance",
    ".run-index": "17.run_index",
    ".create-subagents": "X12.create_subagents",
    ".creation-roots": "X13.creation_roots",
    "subagent_orphan_supervision": "X14.orphan_supervision",
    ".projection_pending": "A07.projection_pending",
    "background_dispatch": "B01.background_dispatch",
    "daily": "R14.daily",
}
_GATEWAY = {
    "requests/inbox-admission": "G.inbox_admission",
    "requests/terminal": "G.terminal",
    "requests/pending": "G.pending",
    "requests/processing": "G.processing",
    "requests/done": "G.done",
    "requests/failed": "G.failed",
    "responses": "G.responses",
    "turn_transitions": "G.turn_transitions",
    "terminal_replays": "G.terminal_replays",
    "terminal_closeout_intents": "G.terminal_closeout",
    "projection_state/terminal_complete": "G.terminal_complete",
    "projection_state/recovery_pending": "G.recovery_pending",
    "projection_state": "G.projection_state",
    "request-ready": "G.request_ready",
    "input_receipts": "G.input_receipts",
    "client_outbox": "G.client_outbox",
    "read_views": "G.read_views",
    "control_operations": "G.control_operations",
    "archive/segments": "G.terminal_segments",
    "archive/receipts": "G.receipts",
    "archive": "G.archive",
    "history": "G.history",
    "gateway_requests": "G.history",
    "channel-delivery": "G.channel_delivery",
}
_OWNER = {
    "data/plugins/environments/": "OUT.plugin_env",
    "memory_archive/tokens/": "M2.tokens",
    "memory_archive/runtime_facts/": "M4.runtime_facts",
    "memory_archive/.runtime_facts.lifecycle": "M4.runtime_facts",
    "memory_archive/.runtime_facts.latest-run-intent": "M5.run_intent",
    "memory_archive/snapshots/context_bundles/": "M6.context_bundles",
    "memory_archive/snapshots/tool_manifests/": "M7.tool_manifests",
    "memory_archive/snapshots/": "M12.snapshots",
    "persona/thread_prefix": "M8.thread_prefix",
    "memory/long_term/memory_text_vectors": "M9.text_vectors",
    "memory/curator/": "M10.curator",
    "memory/hooks/": "M13.hooks",
    "memory/migration": "G01.memory_migration",
    "memory/.migration": "G01.memory_migration",
    "cache/owner_wake_scan/": "J6.owner_wake",
    "trash/.memory-retention": "J7.retention",
    "scripts/.assets": "X16.assets",
    "audit/": "H0.audit",
    "sessions/": "S2.sessions",
    "workspace/runtime/services/subagent_capacity/": "05.capacity",
    "agents/": "S3.agents",
    "artifact_backups/": "S3.artifact_backups",
}
_CONFIG = {"permissions.json", "quota.json", "retention.json", "memory_policy.json",
           "skill_policy.json", "tool_policy.json"}
_MEMORY = {"memory.md", "memory-hot.md", "memory/routing/INDEX.md", "memory/ops.jsonl",
           "memory/candidates.jsonl", "memory/long_term/memory.jsonl"}


def _lookup(path: str, rules: dict[str, str], default: str) -> str:
    return next((label for prefix, label in rules.items() if path.startswith(prefix)), default)


_WORK = {
    "run_workspace.json": "R01.run_workspace",
    "state.json": "R02.run_state",
    "task.yaml": "R03.task",
    "timeline.jsonl": "R04.timeline",
    "refs/artifacts/manifest": "R05.refs_manifest",
    "artifacts/manifest": "R06.artifacts_manifest",
    "blobs/tool_outputs/index": "R15.outputs_index",
    "blobs/tool_outputs": "R16.outputs",
    "summaries/current_summary.md": "OUT.workspace",
    "shared/": "OUT.workspace",
    "collab/": "OUT.workspace",
}
_RUN = {
    "canonical_state.json": "A03.canonical_state",
    "task.json": "A05.run_projection",
    "run.json": "A05.run_projection",
    "state.json": "R07.agent_state",
    "checkpoint.json": "R07.agent_state",
    "timeline.jsonl": "R08.agent_timeline",
    "events.jsonl": "R08.agent_events",
    "artifacts.jsonl": "R08.agent_artifacts",
    "artifacts/manifest": "R06.artifacts_manifest",
    "progress/": "R09.agent_progress",
    "projection_": "R10.projection",
    "reports/runner_result": "R13.runner",
    "reports/": "R11.reports",
    "execution_context.": "R12.context",
    "context_bundle.": "R12.context",
    "EXECUTION_CONTEXT.": "R12.context",
    "CONTEXT_BUNDLE.": "R12.context",
    "logs/runner_": "R13.runner",
    "output.json": "R13.runner",
    "RUNNER_RESULT.md": "R13.runner",
    "agent.yaml": "OUT.workspace",
    "task.md": "OUT.workspace",
    "summary.md": "OUT.workspace",
    "final_report.md": "OUT.workspace",
    "findings.jsonl": "OUT.workspace",
    "lessons.jsonl": "OUT.workspace",
    "data/": "OUT.workspace",
}


def _task(path: str, fallback: str) -> str:
    if "/output/" in path:
        return "OUT.workspace"
    _, marker, work = path.partition("/work/")
    if not marker:
        return fallback
    if work.startswith("agents/"):
        return _lookup(work.split("/", 2)[-1], _RUN, fallback)
    return _lookup(work, _WORK, fallback)


def _workspace(path: str) -> str:
    area, _, tail = path.partition("/")
    if area == "conversations":
        if tail.startswith("messages/") and ".jsonl.dedupe.sqlite3" in tail:
            return "14.message_dedupe"
        return _lookup(tail, _CONVERSATIONS, "S2.conversations")
    if area == "local_store":
        if tail.startswith(("files/.dir-routing.", ".files.dir-routing.")):
            return "X9.dir_routing"
        if tail.startswith("files/"):
            return "X11.local_store_files"
        return "X10.local_events" if tail.startswith("events") else "02.local_db"
    if area == "subagents":
        if tail.startswith("tasks/"):
            return _task(tail, "S3.subagent_workspace")
        if tail.endswith("/task.json"):
            return "A01.subagent_task"
        if tail.endswith("/run.json"):
            return "A02.subagent_run"
        if tail.endswith("/.canonical_state"):
            return "A04.canonical_guard"
        if tail.endswith("/.projection_publication.json"):
            return "A06.publication"
        return _lookup(tail, _SUB, "S3.subagents")
    if area == "collaboration":
        return "07.collaboration"
    if area.startswith(".conversations-observations"):
        return "06.observations"
    return "S3.workspace_runtime"


def _owner(path: str) -> str:
    if path.startswith("workspace/runtime/workspaces/"):
        return _workspace(path.split("/", 4)[-1])
    if path.startswith("workspace/") and not path.startswith("workspace/runtime/"):
        return "OUT.workspace"
    if path in {"AGENTS.md", "SOUL.md", "USER.md"}:
        return "OUT.persona"
    if path in _CONFIG or path.startswith("config/"):
        return "OUT.config"
    if (path in _MEMORY or path.startswith(("memory/daily/", "memory/lessons/"))
            or path.startswith("memory/long_term/memory.jsonl.generations/")
            and path.rsplit("/", 1)[-1].startswith(("active-", "cold-", "legacy-quarantine"))):
        return "OUT.memory"
    if path.startswith("memory_archive/tokens/") and ".sqlite" in path:
        return "M1.tokens_db"
    if path.startswith("data/") and not path.startswith("data/plugins/environments/"):
        return _lookup(path[5:], _DATA, "data.other")
    if path.startswith(("runs/", "tasks/")):
        return _task(path, "S3.runs" if path.startswith("runs/") else "S3.tasks")
    return _lookup(path, _OWNER, _lookup(path, _ROOT, "owner.other"))


def classify(relative: str) -> tuple[str, str]:
    """仅接收 Home 相对名。先按根切分，再用固定族名；未知类型仍计入平台。"""
    parts = relative.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("需要规范的相对名")
    kind, path = GATEWAY, relative
    if parts[:2] == ["owners", "local"] and len(parts) >= 4:
        kind, path = (LOCAL if parts[2] == "main" else "local/users"), "/".join(parts[3:])
    elif parts[:2] == ["owners", "providers"] and len(parts) >= 6:
        kind = ({"users": USER, "groups": GROUP}.get(parts[3]) if parts[2] == "feishu" else None)
        kind, path = kind or "other/providers", "/".join(parts[5:])
    shared = "workspace/runtime/services/gateway/"
    lock = path.endswith(_LOCK)
    base = path.removesuffix(".lock").removesuffix(".guard").removesuffix(".wlock")
    if path.startswith(shared):
        kind, family = GATEWAY, _lookup(base[len(shared):], _GATEWAY, "G.process")
        if base.endswith(".chunks.jsonl"):
            family += ".chunks"
    elif kind != GATEWAY:
        family = _owner(base)
    else:
        family = _lookup(base, {"global_index/": "I.global_index",
                               "system/backups/memory-migration/": "M11.migration_backups",
                               "cache/task_locator": "I.task_locator", "config/": "OUT.config"},
                         "gateway.shared")
    if family.startswith("OUT.") and not lock:
        return kind, family
    if lock:
        return kind, "lock:" + family.removeprefix("OUT.")
    if _DB.search(base):
        shape = "sqlite"
    elif base.endswith(".json"):
        shape = "json"
    elif base.endswith((".jsonl", ".log")) or family in {"X11.local_store_files", "M11.migration_backups"}:
        shape = "history"
    else:
        shape = "other"
    return kind, f"{shape}:{family}"
