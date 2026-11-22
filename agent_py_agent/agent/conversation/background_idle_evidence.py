"""闲置退役只认可目标线程的持久活动和当前义务。"""
from __future__ import annotations

import json
import math
import sqlite3
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from ..common.nofollow_fs import read_bytes_beneath
from ..contracts.protocol_status import SUBAGENT_ENDED_STATUSES
from ..io.readonly_sqlite import readonly_sqlite_connection
from ..memory_store.retention_scan_budget import RetentionScanBudget
from ..runtime_db.current_obligations import _RUN_OPEN
from ..runtime_db.schema import runtime_db_path
from ..user_space.directory_paging import directory_page
from .background_team_lifecycle import (
    background_identity,
    bound_subscription_controller,
    identity_outstanding,
)
from .claim_activity_projection import claim_activity_state
from .managed_subscriptions import ManagedSubscriptionService
from .managed_subscriptions import has_open_obligation as subscription_has_open_obligation
from .models import ProgressPolicy, WakeSignal
from .session_tasks import has_open_obligation

_PAGE_LIMIT = 16
# 空前缀仅保存原分页游标与已比较的时标；有界且进程重启后可重新取证。
_SCANS: OrderedDict = OrderedDict()
_SCAN_LOCK = Lock()


@dataclass(frozen=True, slots=True)
class IdleActivityEvidence:
    eligible: bool
    reason: str
    source_stamps: tuple = ()


def _timestamp(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("idle_activity_timestamp_unknown")
    return value


def _stamp(path: Path):
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    if not (stat.S_ISREG(value.st_mode) or stat.S_ISDIR(value.st_mode)):
        raise ValueError("idle_activity_source_type_unknown")
    return value.st_dev, value.st_ino, value.st_mtime_ns, value.st_ctime_ns, value.st_size


def _remember_scan(key, value):
    with _SCAN_LOCK:
        _SCANS[key] = value
        _SCANS.move_to_end(key)
        while len(_SCANS) > 128:
            _SCANS.popitem(last=False)


def _task_evidence(task_store, thread, cutoff):
    version = task_store.obligation_source_version()
    root = task_store.storage.root
    key = (str(root), thread.owner_id, thread.thread_id, "session_tasks")
    with _SCAN_LOCK:
        saved = _SCANS.get(key)
    if saved is not None and saved[0] == version:
        _, cursor, latest, complete = saved
        if complete:
            return version, latest
    else:
        cursor, latest = None, 0.0
    page = task_store.list_page(limit=_PAGE_LIMIT, cursor=cursor, target_thread_id=thread.thread_id,
                                projection_only=True)
    if page["coverage"] != "complete" or page["load_errors"]:
        if cursor is not None:
            # 过期/换代的原游标不能继续使用。
            _remember_scan(key, (version, None, 0.0, False))
        elif page["coverage"] == "initializing" and not page["load_errors"]:
            names, _position, complete = directory_page(root, ("session_tasks",), {}, _PAGE_LIMIT,
                                                        require_dir_fd=False)
            if complete and not any(name.endswith(".json") for name in names):
                if task_store.obligation_source_version() == version:
                    return version, latest
        raise ValueError("idle_session_task_coverage_unknown")
    for task in page["items"]:
        if task.target_thread_id != thread.thread_id:
            raise ValueError("idle_session_task_scope_unknown")
        if has_open_obligation(task.to_dict()):
            raise ValueError("idle_session_task_outstanding")
        created, updated = _timestamp(task.created_at), _timestamp(task.updated_at)
        if updated < created:
            raise ValueError("idle_session_task_clock_unknown")
        latest = max(latest, updated)
        if latest >= cutoff:
            raise ValueError("idle_session_task_recent")
    following = page["next_cursor"]
    if (following is not None and following == cursor) or task_store.obligation_source_version() != version:
        raise ValueError("idle_session_task_coverage_changed")
    _remember_scan(key, (version, following, latest, following is None))
    if following is not None:
        raise ValueError("idle_session_task_scan_pending")
    return version, latest


def _shelf_proof(storage, directory, thread, model):
    version = _stamp(directory)
    key = (str(directory), thread.owner_id, thread.thread_id)
    with _SCAN_LOCK:
        saved = _SCANS.get(key)
    cursor = saved[1] if saved is not None and saved[0] == version else {}
    if cursor is None:
        return directory, version
    parts = directory.relative_to(storage.root).parts
    names, following, complete = directory_page(storage.root, parts, cursor, _PAGE_LIMIT,
                                                require_dir_fd=False)
    for name in names:
        if not name.endswith(".json"):
            continue
        raw = read_bytes_beneath(storage.root, (*parts, name), max_bytes=256 * 1024)
        row = json.loads(raw)
        if not isinstance(row, dict) or not isinstance(row.get("thread_id"), str) or not row["thread_id"]:
            raise ValueError("idle_current_obligation_unknown")
        item = model.from_dict(row)
        if isinstance(item, ProgressPolicy):
            if type(row.get("enabled", True)) is not bool or item.policy_id != name[:-5]:
                raise ValueError("idle_progress_policy_unknown")
            pending = item.enabled
        else:
            if item.status not in {"pending", "handled"} or item.wake_signal_id != name[:-5]:
                raise ValueError("idle_wake_unknown")
            pending = item.status == "pending"
        if item.thread_id == thread.thread_id and pending:
            raise ValueError("idle_current_obligation_outstanding")
    if _stamp(directory) != version or (not complete and following == cursor):
        raise ValueError("idle_current_obligation_changed")
    _remember_scan(key, (version, None if complete else following))
    if not complete:
        raise ValueError("idle_current_obligation_scan_pending")
    return directory, version


def _catalog_evidence(host, thread):
    storage = host.conversation_store.storage
    versions = tuple(_shelf_proof(storage, directory, thread, model) for directory, model in (
        (storage.wake_queue_dir / "urgent", WakeSignal),
        (storage.wake_queue_dir / "normal", WakeSignal),
        (storage.policies_dir, ProgressPolicy),
    ))
    paths = [storage.guidance_path("thread", thread.thread_id), storage.background_claims_dir]
    catalog = getattr(host, "business_spaces_catalog", None)
    if catalog is None:
        from .business_spaces import BusinessSpaceService

        catalog = BusinessSpaceService(host.home_paths.owner_home_dir, owner_id=thread.owner_id, enabled=True)
    if catalog.owner_id != thread.owner_id:
        raise ValueError("idle_business_catalog_scope_unknown")
    path = Path(catalog.state_path)
    version = _stamp(path)
    if version is not None and version[-1] > 256 * 1024:
        raise ValueError("idle_business_catalog_budget")
    catalog_version = catalog.reference_source_identity()
    state = catalog._read()
    for sub in ManagedSubscriptionService(catalog)._rows(state).values():
        if not subscription_has_open_obligation(sub):
            continue
        target = (bound_subscription_controller(state, sub, thread.owner_id)
                  or sub.get("agent_id") or sub.get("target_agent_id") or sub.get("thread_id"))
        if not target or target == thread.thread_id:
            raise ValueError("idle_subscription_obligation_or_unknown")
    return (*versions, *((path, _stamp(path)) for path in paths)), catalog, catalog_version


def _message_evidence(store, thread, cutoff):
    message_store = store.messages
    before = message_store.history_revision(thread.thread_id)
    if before == (None, None):
        return before, 0.0
    budget = RetentionScanBudget(32, 256 * 1024, time.monotonic() + .025)
    page = message_store.history_page_report(thread.thread_id, limit=1, read_budget=budget)
    if page.errors or budget.exhausted() or message_store.history_revision(thread.thread_id) != before:
        raise ValueError("idle_message_coverage_unknown")
    latest = max((_timestamp(row.created_at) for row in page.rows), default=0.0)
    if latest >= cutoff:
        raise ValueError("idle_message_recent")
    return before, latest


def _scheduler_evidence(host, thread):
    from ..assets.workspace_assets import _BATCH_FILE
    from ..scheduler.repository import (
        _ACTIVE_RUN_STATUSES,
        _parse_json_object_bytes,
        parse_scheduler_job,
        validate_scheduler_store,
    )

    home = host.home_paths
    repository = getattr(host, "scheduler_repository", None)
    source = Path(home.owner_scheduler_dir) / "store.json"
    if repository is not None and Path(repository.store_path) != source:
        raise ValueError("idle_scheduler_scope_unknown")
    owner = {"provider": home.owner_provider, "kind": home.owner_kind, "id": home.owner_id}
    asset_batch = Path(home.owner_home_dir) / _BATCH_FILE
    before = _stamp(source)
    if _stamp(asset_batch) is not None:
        raise ValueError("idle_scheduler_publication_pending")
    if before is not None and before[-1] > 256 * 1024:
        raise ValueError("idle_scheduler_budget")
    if before is not None:
        data = read_bytes_beneath(source.parent, (source.name,), max_bytes=256 * 1024)
        if data is None or len(data) != before[-1]:
            raise ValueError("idle_scheduler_changed")
        payload, error = _parse_json_object_bytes(source, data)
        snapshot = validate_scheduler_store(payload, error, owner)
        associated = set()
        for key, raw in snapshot["jobs"].items():
            job, error = parse_scheduler_job(raw, owner)
            if error or job["job_id"] != key:
                raise ValueError("idle_scheduler_job_unknown")
            if thread.thread_id not in {job["thread_id"], job.get("source_thread_id")}:
                continue
            associated.add(key)
            if subscription_has_open_obligation({**job, "state": job["status"]}):
                raise ValueError("idle_scheduler_job_outstanding")
        for run in snapshot["runs"].values():
            if (not isinstance(run, dict) or run.get("owner") != owner
                    or run.get("status") not in _ACTIVE_RUN_STATUSES):
                raise ValueError("idle_scheduler_run_unknown")
            if run.get("job_id") in associated or thread.thread_id in {
                run.get("thread_id"), run.get("source_thread_id"), run.get("origin_thread_id")
            }:
                raise ValueError("idle_scheduler_run_outstanding")
    return ((source, before), (asset_batch, None))


def _sqlite_stamps(path):
    return tuple((member, _stamp(member)) for member in (
        path, Path(f"{path}-wal"), Path(f"{path}-shm"), Path(f"{path}-journal"),
    ))


def _child_evidence(host, thread):
    from ..subagents.models import TaskStatus
    from ..subagents.services.persistence.run_index import SubagentRunIndex

    manager = getattr(host, "subagents", None)
    workspace = Path(manager.workspace if manager is not None else host.idle_subagent_workspace)
    index = SubagentRunIndex(workspace, read_only=True)
    stamps = ((workspace, _stamp(workspace)), *_sqlite_stamps(index.path))
    if stamps[1][1] is not None:
        active = tuple(s.value for s in TaskStatus if s.value not in SUBAGENT_ENDED_STATUSES)
        page = index.candidate_page(statuses=active, thread_id=thread.thread_id,
                                    include_unbound_thread=True, include_open_capabilities=True, limit=1)
        if not page.complete or page.pending_ids or page.after or page.run_ids:
            raise ValueError("idle_child_obligation_or_unknown")
    elif stamps[0][1] is not None:
        names, _position, complete = directory_page(workspace.parent, (workspace.name,), {},
                                                    _PAGE_LIMIT, require_dir_fd=False)
        if names or not complete or any(stamp is not None for _path, stamp in stamps[2:]):
            raise ValueError("idle_child_index_unknown")

    runtime = runtime_db_path(host.home_paths.owner_home_dir)
    runtime_stamps = _sqlite_stamps(runtime)
    if runtime_stamps[0][1] is not None:
        deadline = time.monotonic() + .025
        active = _RUN_OPEN.replace("status", "ar.status")
        with readonly_sqlite_connection(runtime, blocking=False, deadline=deadline,
                                        stable_wal_snapshot=True) as conn:
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 64)
            try:
                child = conn.execute(
                    "SELECT 1 FROM agent_runs ar INDEXED BY idx_agent_runs_current_run "
                    "CROSS JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
                    "CROSS JOIN tasks t ON t.task_id=tr.task_id "
                    f"WHERE {active} AND ar.parent_agent_run_id != '' AND t.thread_id=? LIMIT 1",
                    (thread.thread_id,),
                ).fetchone()
            finally:
                conn.set_progress_handler(None, 0)
        if child is not None:
            raise ValueError("idle_runtime_child_outstanding")
        # SQLite's read-only connection can update its SHM coordination file.
        runtime_stamps = tuple((path, stamp) for path, stamp in runtime_stamps if path.suffix != ".db-shm")
    elif any(stamp is not None for _path, stamp in runtime_stamps[1:]):
        raise ValueError("idle_runtime_child_coverage_unknown")
    return (*stamps, *runtime_stamps)


def idle_activity_evidence(host, thread, *, now, idle_seconds):
    """缺字段、时间漂移及不完整原分页均保留该身份；调用方负责原退役事务。"""
    try:
        cutoff = _timestamp(now) - _timestamp(idle_seconds)
        owner = host.home_paths.owner_id
        identity = background_identity(thread)
        if (not owner or owner != thread.owner_id or identity is None
                or Path(thread.owner_home) != Path(host.home_paths.owner_home_dir)
                or identity.identity_state not in {"available", "suspended"}):
            return IdleActivityEvidence(False, "idle_scope_or_identity")
        created, updated = _timestamp(thread.created_at), _timestamp(thread.updated_at)
        user = (_timestamp(thread.metadata["last_user_activity_at"])
                if "last_user_activity_at" in thread.metadata else created)
        if updated < created or max(created, updated, user) >= cutoff:
            return IdleActivityEvidence(False, "idle_thread_recent_or_clock_unknown")
        if thread.active_task_ids:
            return IdleActivityEvidence(False, "idle_thread_tasks_outstanding")
        store = host.conversation_store
        tasks, task_activity = _task_evidence(store.session_tasks, thread, cutoff)
        if task_activity >= cutoff:
            return IdleActivityEvidence(False, "idle_session_task_recent")
        claim_state = claim_activity_state(store.storage, thread.thread_id)
        if claim_state:
            return IdleActivityEvidence(False, "idle_claim_" + claim_state)
        message_revision, message_activity = _message_evidence(store, thread, cutoff)
        stamps, catalog, catalog_version = _catalog_evidence(host, thread)
        stamps = (*stamps, *_scheduler_evidence(host, thread), *_child_evidence(host, thread))
        refs, _ = identity_outstanding(host, thread, session_tasks_verified=True, idle_sources_verified=True)
        if refs:
            return IdleActivityEvidence(False, "idle_obligations_outstanding")
        if (store.session_tasks.obligation_source_version() != tasks
                or store.messages.history_revision(thread.thread_id) != message_revision
                or catalog.reference_source_identity() != catalog_version
                or any(_stamp(path) != stamp for path, stamp in stamps)):
            return IdleActivityEvidence(False, "idle_sources_changed")
    except (AttributeError, OSError, ValueError, TypeError, OverflowError, KeyError, RuntimeError, sqlite3.Error) as error:
        return IdleActivityEvidence(False, str(error) if str(error).startswith("idle_") else "idle_sources_unreadable")
    return IdleActivityEvidence(True, "idle_proven", (
        owner, thread.thread_id, identity.identity_revision, created, updated, user,
        task_activity, tasks, message_revision, message_activity, catalog_version, stamps,
    ))
