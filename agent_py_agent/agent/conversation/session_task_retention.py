# LLM: 仅退役已结清终态任务的正文；canonical身份、去重证明、取消与学习责任原样保留。
# 模块用途: 用有界游标扫描会话任务，严格复核责任后经协调器写门压缩正文。
from __future__ import annotations

import math
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from ..common.opaque_id import validate_opaque_id
from ..runtime_errors import DataCorruptionError
from ..user_space.storage_lanes import (
    STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT,
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
    _real_directory,
    lane_cycle_generation,
    lane_directory_entry,
    owner_conversation_roots,
    owner_retention_override,
)
from .session_task_report import result_report_key
from .session_tasks import (
    SESSION_TASK_TERMINAL_STATUSES,
    SessionTask,
    SessionTaskStore,
    read_json_file_report,
)
from .store_layout import ConversationStorage
from .store_wake_publication import publication_receipt

# 终态会话任务正文默认保留三十天；任务身份和去重证明永久沿原记录保存。
SESSION_TASK_PAYLOAD_RETENTION_DAYS = 30


# LLM: 仅依据原metadata结构化事实；未知形状与未完成学习/取消交接不能变成删除许可。
# 函数用途: 返回必须保留正文的元数据责任，供扫描者和记录锁内末核共用。
def _metadata_keep_reason(metadata: dict) -> str:
    control = metadata.get("cancellation_control", {})
    if not isinstance(control, dict):
        return "cancellation_unknown"
    for key in ("outstanding_refs", "execution_outstanding_refs", "session_task_outstanding_refs", "resource_refs"):
        if key in control and not isinstance(control[key], list):
            return "cancellation_unknown"
    for key in ("model_worker_exit_unknown", "claim_finished", "resources_prepared", "resources_confirmed"):
        if key in control and type(control[key]) is not bool:
            return "cancellation_unknown"
    if any(control.get(key) for key in ("outstanding_refs", "execution_outstanding_refs", "session_task_outstanding_refs")):
        return "cancellation_pending"
    if (control.get("model_worker_exit_unknown") or control.get("execution_ref") and control.get("claim_finished") is not True
            or control.get("resources_confirmed") is False
            or control.get("resource_refs") and (control.get("resources_prepared") is not True
                                               or control.get("resources_confirmed") is not True)):
        return "cancellation_pending"
    enqueue = metadata.get("task_learning_enqueue")
    if enqueue is not None:
        if not isinstance(enqueue, dict):
            return "learning_unknown"
        if (enqueue.get("status") not in {"enqueued", "duplicate", "ineligible", "conflict"}
                or enqueue.get("status") == "ineligible" and enqueue.get("reason") in {
                    "canonical_completion_reader_unbound", "canonical_completion_unconfirmed", "trajectory_required", "queue_full"}):
            return "learning_pending"
    elif any(key in metadata for key in ("task_learning_candidate", "trusted_task_completion", "task_completion_proof")):
        return "learning_pending"
    return ""


# LLM: 只读准确责任回执；缺失、非普通文件、多链接、链接父链及损坏均保留，不初始化队列。
# 函数用途: 重核学习wake与原sender结果回报是否已耐久结清。
def _task_keep_reason(storage, task) -> str:
    from ..user_space import kept_files

    reason = _metadata_keep_reason(task.metadata)
    if reason:
        return reason
    wake_id = task.metadata.get("task_learning_wake_id")
    if wake_id:
        validate_opaque_id(wake_id, kind="wake_signal_id")
        settled = False
        for path in (storage.wake_handled_dir / f"{wake_id}.json", storage.wake_quarantine_path(wake_id),
                     storage.wake_quarantine_archive_path(wake_id)):
            if kept_files.active_ref(path) is not None:
                if kept_files.exists(path):
                    settled = True
                    break
                continue
            if not _real_directory(storage.root, path.parent.relative_to(storage.root).parts):
                continue
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return "learning_unknown"
            settled = True
            break
        if not settled:
            return "learning_pending"
    if task.sender_thread_id:
        path = storage.wake_dedupe_path(task.sender_thread_id, result_report_key(task))
        if kept_files.active_ref(path) is not None:
            if not kept_files.exists(path):
                return "report_pending"
        else:
            if not _real_directory(storage.root, path.parent.relative_to(storage.root).parts):
                return "report_pending"
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                return "report_pending"
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return "report_unknown"
        if publication_receipt(storage, task.sender_thread_id, result_report_key(task)) != "handled":
            return "report_pending"
    return ""


# LLM: 不建第二份任务账；首次到期候选才取一次pin快照，未知责任保留；所有变更走原写门。
# 函数用途: 分片退役已结清会话任务正文，并返回真实文件差额与可续游标。
def maintain_session_task_payloads_lane(request) -> dict:
    from ..memory_store.retention_scan import current_retention_pins

    receipt = {"cursor": dict(request.cursor), "complete": False, "items": 0, "bytes": 0,
               "deleted_items": 0, "freed_bytes": 0, "protected": {}, "skipped": {}, "errors": []}
    if request.legal_hold:
        return {**receipt, "complete": True, "deferred_reason": "legal_hold"}
    budget = request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS)
    if request.budget.exhausted():
        return receipt
    roots = owner_conversation_roots(request.home)
    days = owner_retention_override(request.home, "session_task_payload_days", SESSION_TASK_PAYLOAD_RETENTION_DAYS)
    root_index = request.cursor.get("root", 0)
    root_index = root_index if type(root_index) is int and 0 <= root_index <= len(roots) else 0
    generation = lane_cycle_generation(request.cursor)
    receipt["cycle_generation"] = generation
    position = request.cursor.get("directory", {})
    if "after" in request.cursor and "directory" not in request.cursor:
        root_index = 0
    owner = Path(request.home.owner_home_dir)
    pins = None
    pin_errors = []
    from ..user_space import kept_files

    for index in range(root_index, len(roots)):
        root = roots[index]
        storage = ConversationStorage(root, initialize=False)
        store = SessionTaskStore(storage)
        tasks_dir = root / "session_tasks"
        parts = tasks_dir.relative_to(owner).parts
        kept_mode = kept_files.active_dir(tasks_dir) is not None
        while not budget.exhausted(receipt["items"], receipt["bytes"]):
            previous = position
            if kept_mode:
                after = str(position.get("kept_after") or "") if isinstance(position, dict) else ""
                remaining_names, _, _ = kept_files.listing_page(tasks_dir, "*.json", after=after, limit=1)
                if not remaining_names:
                    name = None
                    visited = 0
                    complete = True
                    position = {}
                else:
                    name = remaining_names[0]
                    visited = 1
                    complete = False
                    position = {"kept_after": name}
            else:
                try:
                    name, position, visited, complete = lane_directory_entry(
                        owner, parts, position, require_dir_fd=os.name != "nt",
                    )
                except (OSError, ValueError) as exc:
                    receipt["errors"].append({"code": type(exc).__name__, "path": "/".join(parts)})
                    return receipt
            receipt["items"] += visited
            receipt["cursor"] = {"root": index, "directory": position, "cycle_generation": generation}
            if complete:
                break
            if name is None or not name.endswith(".json"):
                continue
            path = tasks_dir / name
            try:
                if kept_mode:
                    item_size = kept_files.stat(path).st_size
                    is_safe = True
                else:
                    info = os.lstat(path)
                    is_safe = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    item_size = info.st_size
                if not is_safe:
                    reason = "unsafe_file"
                elif item_size > budget.max_bytes - receipt["bytes"]:
                    receipt["skipped"]["byte_budget"] = receipt["skipped"].get("byte_budget", 0) + 1
                    continue
                else:
                    receipt["bytes"] += item_size
                    report = read_json_file_report(path, context="session_task.retention")
                    if report.load_error or not report.payload:
                        raise ValueError("unreadable session task")
                    if report.payload.get("schema_version") != "session_task.v1":
                        raise ValueError("unknown session task schema")
                    if type(report.payload.get("updated_at")) not in (int, float):
                        raise ValueError("invalid session task timestamp")
                    if "metadata" in report.payload and not isinstance(report.payload["metadata"], dict):
                        raise ValueError("invalid session task metadata")
                    try:
                        task = SessionTask.from_dict(report.payload)
                    except OverflowError:
                        raise ValueError("invalid session task timestamp") from None
                    if task.task_id != path.stem:
                        raise ValueError("session task identity mismatch")
                    if task.status not in SESSION_TASK_TERMINAL_STATUSES:
                        reason = "nonterminal"
                    elif not math.isfinite(task.updated_at) or not 0 < task.updated_at <= request.now - days * 86400:
                        reason = "young_or_unknown_age"
                    elif "payload_retired" in task.metadata:
                        reason = "already_retired"
                    else:
                        reason = _task_keep_reason(storage, task)
                        if not reason:
                            if pins is None:
                                pins, _ = current_retention_pins(request.home, roots, pin_errors,
                                    now=datetime.fromtimestamp(request.now, timezone.utc))
                            if not pins.complete or not pins.complete_for(path, pin_errors):
                                receipt["skipped"]["pins_incomplete"] = 1
                                if not pin_errors:
                                    # 引用投影片尚未追平，保留候选之前的续点供下一拍复核。
                                    receipt["cursor"]["directory"] = previous
                                return {**receipt, "deferred_reason": "pins_incomplete", "complete": bool(pin_errors)}
                            if task.task_id in pins.ids or pins.protects(path, []):
                                reason = "pinned"
                            else:
                                body = store._body_index_path(task.body_dedupe_key) if task.body_dedupe_key else None
                                body_size = (
                                    (kept_files.stat(body).st_size if kept_files.exists(body) else 0)
                                    if (body is not None and kept_mode)
                                    else (os.lstat(body).st_size if body is not None and body.exists() else 0)
                                )
                                changed = request.run_write(lambda task=task: pins.still_current() and store.retire_payload(
                                    task.task_id, expected_updated_at=task.updated_at, now=request.now))
                                if changed:
                                    after_size = kept_files.stat(path).st_size if kept_mode else os.lstat(path).st_size
                                    remaining_body = (
                                        (kept_files.stat(body).st_size if kept_files.exists(body) else 0)
                                        if (body is not None and kept_mode)
                                        else (os.lstat(body).st_size if body is not None and body.exists() else 0)
                                    )
                                    receipt["freed_bytes"] += max(0, item_size - after_size + body_size - remaining_body)
                                    receipt["deleted_items"] += 1
                                    continue
                                reason = "changed_during_scan"
                receipt["protected"][reason] = receipt["protected"].get(reason, 0) + 1
            except (OSError, ValueError, TypeError, KeyError, DataCorruptionError) as exc:
                receipt["protected"]["read_or_write_error"] = receipt["protected"].get("read_or_write_error", 0) + 1
                if len(receipt["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
                    receipt["errors"].append({"code": type(exc).__name__, "path": str(path.relative_to(request.home.owner_home_dir))})
        else:
            return receipt
        position = {}
        receipt["cursor"] = {"root": index + 1, "directory": position, "cycle_generation": generation}
    generation += 1
    return {**receipt, "cursor": {"cycle_generation": generation}, "cycle_generation": generation, "complete": True}
