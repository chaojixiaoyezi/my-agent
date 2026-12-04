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
from .background_idle_policy_evidence import idle_policy_evidence
from .background_team_lifecycle import background_identity, identity_outstanding
from .claim_activity_projection import claim_activity_state
from .message_scan import transcript_manifest
from .models import ProgressPolicy, WakeSignal
from .session_tasks import has_open_obligation

# 限制一页任务、运行或旧目录的核验条目数，未追平前保留原身份。
_IDLE_ACTIVITY_PAGE_MAX_ENTRIES = 16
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
    page = task_store.list_page(limit=_IDLE_ACTIVITY_PAGE_MAX_ENTRIES, cursor=cursor, target_thread_id=thread.thread_id,
                                projection_only=True)
    if page["coverage"] != "complete" or page["load_errors"]:
        if cursor is not None:
            # 过期/换代的原游标不能继续使用。
            _remember_scan(key, (version, None, 0.0, False))
        elif page["coverage"] == "initializing" and not page["load_errors"]:
            names, _position, complete = directory_page(root, ("session_tasks",), {}, _IDLE_ACTIVITY_PAGE_MAX_ENTRIES,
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


def _directory_proof(root, directory, scope, verify_entry, *, pending_reason):
    """复用原目录续点，预算用完只保留未读取的固定短页。"""
    version = _stamp(directory)
    key = (str(directory), *scope)
    with _SCAN_LOCK:
        saved = _SCANS.get(key)
    if saved is not None and saved[0] == version:
        _, cursor, remaining, complete = saved
        if complete:
            return directory, version
    else:
        cursor, remaining, complete = {}, (), False
    parts = directory.relative_to(root).parts
    deadline = time.monotonic() + .025
    if not remaining and cursor is not None:
        names, following, finished = directory_page(root, parts, cursor, 8, require_dir_fd=False)
        if not finished and following == cursor:
            raise ValueError("idle_current_obligation_changed")
        cursor, remaining = (None if finished else following), tuple(names)
    while remaining and time.monotonic() < deadline:
        verify_entry(root, parts, remaining[0])
        remaining = remaining[1:]
    if _stamp(directory) != version:
        raise ValueError("idle_current_obligation_changed")
    complete = cursor is None and not remaining
    _remember_scan(key, (version, cursor, remaining, complete))
    if not complete:
        raise ValueError(pending_reason)
    return directory, version


def _shelf_proof(storage, directory, thread, model):
    def verify_entry(root, parts, name):
        if not name.endswith(".json"):
            return
        raw = read_bytes_beneath(root, (*parts, name), max_bytes=64 * 1024)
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

    return _directory_proof(storage.root, directory, (thread.owner_id, thread.thread_id), verify_entry,
                            pending_reason="idle_current_obligation_scan_pending")


def _shelf_evidence(storage, thread):
    return tuple(_shelf_proof(storage, directory, thread, model) for directory, model in (
        (storage.wake_queue_dir / "urgent", WakeSignal),
        (storage.wake_queue_dir / "normal", WakeSignal),
        (storage.policies_dir, ProgressPolicy),
    ))


def _guidance_evidence(store, thread):
    index = store.guidance.ledger.pending_index()
    paths = (store.storage.guidance_path("thread", thread.thread_id), index.dirty_dir,
             index.journal_path, store.storage.guidance_delivered_path)
    versions = tuple((path, _stamp(path)) for path in paths)
    if index.pending_presence("thread", thread.thread_id) is not False:
        raise ValueError("idle_guidance_obligation_or_unknown")
    return versions


def _message_evidence(store, thread, cutoff):
    message_store = store.messages
    before = message_store.history_revision(thread.thread_id)
    if before == (None, None):
        return before, 0.0
    budget = RetentionScanBudget(32, 256 * 1024, time.monotonic() + .025)
    if before[1] is None:
        raise ValueError("idle_message_coverage_unknown")
    manifest = (transcript_manifest(store.storage.message_path(thread.thread_id))
                if before[0] is not None else None)
    if before[0] is not None and manifest is None:
        raise ValueError("idle_message_coverage_unknown")
    length = before[1][2] + (manifest["hot_base"] if manifest is not None else 0)
    page = message_store.history_page_report(thread.thread_id, limit=1, read_budget=budget)
    if (page.errors or page.after != length or budget.exhausted()
            or message_store.history_revision(thread.thread_id) != before):
        raise ValueError("idle_message_coverage_unknown")
    latest = max((_timestamp(row.created_at) for row in page.rows), default=0.0)
    if latest >= cutoff:
        raise ValueError("idle_message_recent")
    return before, latest


def _sqlite_stamps(path):
    return tuple((member, _stamp(member)) for member in (
        path, Path(f"{path}-wal"), Path(f"{path}-shm"), Path(f"{path}-journal"),
    ))


def _legacy_child_inventory(workspace, owner_root, thread):
    from ..subagents.model_capabilities import capability_request_requires_parent_resolution
    from ..subagents.services.agent_run_state import (
        canonical_state_path_from_payload,
        is_agent_state_locator,
    )
    from ..subagents.services.persistence.run_index import (
        _current_thread_id,
        _inventory_has_locator,
    )
    from ..subagents.services.persistence.service import task_from_payload

    def verify_entry(root, parts, name):
        directory = root.joinpath(*parts, name)
        mode = directory.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise ValueError("idle_child_index_unknown")
        if not stat.S_ISDIR(mode) or not _inventory_has_locator(directory):
            return
        payload = read_bytes_beneath(root, (*parts, name, "task.json"), max_bytes=256 * 1024)
        row = json.loads(payload)
        if not isinstance(row, dict):
            raise ValueError("idle_child_index_unknown")
        canonical = canonical_state_path_from_payload(row, workspace=owner_root)
        if canonical is not None:
            relative = canonical.relative_to(owner_root)
            raw = read_bytes_beneath(owner_root, relative.parts, max_bytes=256 * 1024)
            row = json.loads(raw)
        elif is_agent_state_locator(row):
            raise ValueError("idle_child_index_unknown")
        task = task_from_payload(row)
        if task.id != name or not task.status:
            raise ValueError("idle_child_index_unknown")
        target = _current_thread_id(task)
        if target and target != thread.thread_id:
            return
        if (task.status not in SUBAGENT_ENDED_STATUSES
                or any(capability_request_requires_parent_resolution(request.status) for request in task.capability_requests)):
            raise ValueError("idle_child_obligation_or_unknown")

    return _directory_proof(workspace.parent, workspace, (thread.owner_id, thread.thread_id), verify_entry,
                            pending_reason="idle_child_inventory_scan_pending")


def _runtime_child_proof(runtime, thread, stamps):
    # 按已安装的活跃索引原键续读，而非对全历史或全当前集无界JOIN。
    key = (str(runtime), thread.owner_id, thread.thread_id)
    with _SCAN_LOCK:
        saved = _SCANS.get(key)
    if saved is not None and saved[0] == stamps:
        _, after, complete = saved
        if complete:
            return
    else:
        after = ("", "", 0)
    deadline = time.monotonic() + .025
    active = _RUN_OPEN.replace("status", "ar.status")
    with readonly_sqlite_connection(
        runtime, blocking=False, deadline=deadline, stable_wal_snapshot=True, require_private_directory=False,
    ) as conn:
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 64)
        try:
            rows = conn.execute(
                "SELECT ar.run_id,ar.task_run_id,ar.rowid,ar.parent_agent_run_id,t.thread_id,t.owner_id "
                "FROM agent_runs ar INDEXED BY idx_agent_runs_current_run "
                "LEFT JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
                "LEFT JOIN tasks t ON t.task_id=tr.task_id "
                f"WHERE {active} AND (ar.run_id,ar.task_run_id,ar.rowid)>(?,?,?) "
                "ORDER BY ar.run_id,ar.task_run_id,ar.rowid LIMIT ?", (*after, _IDLE_ACTIVITY_PAGE_MAX_ENTRIES),
            ).fetchall()
        finally:
            conn.set_progress_handler(None, 0)
    for row in rows:
        if row[5] != thread.owner_id or row[3] and row[4] in {"", thread.thread_id}:
            raise ValueError("idle_runtime_child_obligation_or_unknown")
    complete = len(rows) < _IDLE_ACTIVITY_PAGE_MAX_ENTRIES
    _remember_scan(key, (stamps, tuple(rows[-1][:3]) if rows else after, complete))
    if not complete:
        raise ValueError("idle_runtime_child_scan_pending")


def _indexed_child_proof(index, thread, stamps):
    key = (str(index.path), thread.owner_id, thread.thread_id)
    with _SCAN_LOCK:
        saved = _SCANS.get(key)
    if saved is not None and saved[0] == stamps:
        _, after, complete = saved
        if complete:
            return
    else:
        after = ""
    deadline = time.monotonic() + .025
    with index.committed() as conn:
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 64)
        try:
            conn.execute("BEGIN")
            index._require_complete(conn)
            rows = conn.execute(
                "SELECT candidate.run_id, (SELECT CASE WHEN COUNT(*)=1 THEN MIN(m.scope_id) END "
                "FROM membership m WHERE m.run_id=candidate.run_id AND m.kind='thread') FROM ("
                "SELECT run_id FROM runs INDEXED BY runs_active WHERE active=1 AND run_id>? "
                "UNION SELECT run_id FROM membership WHERE scope_id='' AND kind='capability' AND run_id>? "
                "ORDER BY run_id LIMIT ?) candidate",
                (after, after, _IDLE_ACTIVITY_PAGE_MAX_ENTRIES),
            ).fetchall()
        finally:
            conn.set_progress_handler(None, 0)
    if any(target in {None, "", thread.thread_id} for _, target in rows):
        raise ValueError("idle_child_obligation_or_unknown")
    complete = len(rows) < _IDLE_ACTIVITY_PAGE_MAX_ENTRIES
    _remember_scan(key, (stamps, rows[-1][0] if rows else after, complete))
    if not complete:
        raise ValueError("idle_child_index_scan_pending")


def _child_evidence(host, thread):
    from ..subagents.services.persistence.run_index import SubagentRunIndex

    manager = getattr(host, "subagents", None)
    if manager is None:
        workspace = Path(host.idle_subagent_workspace)
    else:
        workspace = Path(manager.workspace)
    owner_root = Path(host.home_paths.owner_home_dir)
    if not (workspace.absolute().is_relative_to(owner_root.absolute())
            and workspace.resolve().is_relative_to(owner_root.resolve())):
        raise ValueError("idle_child_workspace_scope_unknown")
    index = SubagentRunIndex(workspace, read_only=True)
    stamps = ((workspace, _stamp(workspace)), *_sqlite_stamps(index.path))
    if stamps[1][1] is not None:
        stamps = tuple((path, stamp) for path, stamp in stamps if not path.name.endswith("-shm"))
        _indexed_child_proof(index, thread, stamps)
    elif any(stamp is not None for _path, stamp in stamps[2:]):
        raise ValueError("idle_child_index_unknown")
    elif stamps[0][1] is not None:
        _legacy_child_inventory(workspace, owner_root, thread)

    runtime = runtime_db_path(owner_root)
    runtime_stamps = _sqlite_stamps(runtime)
    if runtime_stamps[0][1] is not None:
        # SHM read-mark 由正常只读连接推进，不是提交代次。
        runtime_stamps = tuple((path, stamp) for path, stamp in runtime_stamps if path.suffix != ".db-shm")
        # 目录权限变化不更新库文件时标，也必须使缓存的只读证明失效。
        runtime_stamps = (*runtime_stamps, (runtime.parent, _stamp(runtime.parent)))
        _runtime_child_proof(runtime, thread, runtime_stamps)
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
                or thread.owner_home and Path(thread.owner_home) != Path(host.home_paths.owner_home_dir)
                or not host.conversation_store.storage.root.resolve().is_relative_to(
                    Path(host.home_paths.owner_home_dir).resolve())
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
        claim_directory = store.storage.background_claims_dir
        claim_version = _stamp(claim_directory)
        claim_state = claim_activity_state(store.storage, thread.thread_id)
        if claim_state:
            return IdleActivityEvidence(False, "idle_claim_" + claim_state)
        message_revision, message_activity = _message_evidence(store, thread, cutoff)
        policy_stamps, catalog, catalog_version = idle_policy_evidence(host, thread)
        stamps = (*policy_stamps, (claim_directory, claim_version),
                  *_shelf_evidence(store.storage, thread), *_guidance_evidence(store, thread),
                  *_child_evidence(host, thread))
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
