"""旧业务数据逐页封存。源记录和旧选择格式保留供回滚读取。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..common.nofollow_fs import read_bytes_beneath, write_bytes_atomic_beneath
from ..conversation.retired_business import (
    SESSION_SPACE_KEY,
    legacy_business_assignment,
    legacy_business_thread,
)
from ..conversation.store_layout import ConversationStorage
from ..conversation.store_threads import ThreadStore
from ..workflows.models import redact_bearer_values
from .directory_paging import directory_page
from .storage_lanes import owner_conversation_roots

_ARCHIVE = ("data", "retired_business", "v1")
_RECEIPT = (*_ARCHIVE, "receipt.json")
_MAX_SOURCE_BYTES = 16 * 1024 * 1024
_PAGE_ITEMS = 24
# 这些集合包含旧业务记录。正在使用的通知和命令审批留在各自原存储。
_COLLECTIONS = frozenset({"autonomy_grants", "autonomy_policy", "scope_rules", "scope_task_rules",
                          "scope_task_scopes", "scope_task_constraints", "policy_command_rules", "policy_tool_config"})


def _read(root, parts):
    raw = read_bytes_beneath(root, parts, max_bytes=_MAX_SOURCE_BYTES)
    if raw is None:
        return None
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("BUSINESS_RETIREMENT_RECORD_INVALID")
    return result


def _publish(root, parts, value):
    write_bytes_atomic_beneath(
        root, parts, json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode(),
    )


def _archive(root, source, value):
    identity = hashlib.sha256("/".join(source).encode()).hexdigest()
    parts = (*_ARCHIVE, "records", identity[:2], identity + ".json")
    if _read(root, parts) is None:
        _publish(root, parts, {"source": source, "record": redact_bearer_values(value)})


def _thread_record(root, parts, thread, owner_id):
    selected = thread.metadata.get(SESSION_SPACE_KEY)
    roster = legacy_business_thread(thread)
    if selected is None and not roster:
        return
    if thread.owner_id not in ("", owner_id):
        raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
    fields = {"thread_id": thread.thread_id, "selected_space": selected, "legacy_worker": roster}
    if roster:
        fields["identity"] = thread.metadata.get("background_agent")
        fields["controller"] = thread.metadata.get("business_controller") is True
    _archive(root, parts, fields)


def _assignment_record(root, parts, task, threads, owner_id):
    if not legacy_business_assignment(task):
        return
    source = threads.load(task.sender_thread_id)
    target = threads.load(task.target_thread_id)
    if any(thread.owner_id != owner_id for thread in (source, target) if thread is not None):
        raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
    # 先保存原终态或未决记录。未知效果保留原派发键、绑定和执行引用。
    _archive(root, parts, {
        "task_id": task.task_id,
        "status": task.status,
        "sender_thread_id": task.sender_thread_id,
        "target_thread_id": task.target_thread_id,
        "task_run_id": task.task_run_id,
        "conversation_request_id": task.conversation_request_id,
        "body_guidance_id": task.body_guidance_id,
        "dedupe_key": task.dedupe_key,
        "result_refs": task.result_refs,
        "business_context": task.metadata.get("business_context"),
        "disposition": ("original_terminal" if task.status in {"done", "failed", "cancelled"}
                        else "unknown_effect" if source is not None and target is not None else "orphaned"),
    })


def archive_retired_wake(home, store, thread, task) -> None:
    """唤醒收口前把准确原记录放进同一 owner 私有归档。"""
    root = Path(home.owner_home_dir)
    owner = str(home.owner_id)
    parts = store.storage.root.absolute().relative_to(root.absolute()).parts
    _thread_record(root, (*parts, "threads", thread.thread_id + ".json"), thread, owner)
    if task is not None:
        _assignment_record(root, (*parts, "session_tasks", task.task_id + ".json"), task, store.threads, owner)


def _archive_page(root, owner, store_parts, lane, names):
    from ..conversation.session_tasks import SessionTaskStore

    storage = ConversationStorage(root.joinpath(*store_parts), initialize=False)
    threads = ThreadStore(storage)
    tasks = SessionTaskStore(storage) if lane == "session_tasks" else None
    for name in names:
        if not name.endswith(".json"):
            continue
        parts = (*store_parts, lane, name)
        if tasks is None:
            thread, error = threads.load_report(name[:-5])
            if error is not None:
                raise ValueError("BUSINESS_RETIREMENT_THREAD_UNREADABLE")
            if thread is not None:
                _thread_record(root, parts, thread, owner)
        elif (task := tasks.load(name[:-5])) is not None:
            _assignment_record(root, parts, task, threads, owner)


def retirement_due(root: Path) -> bool:
    state = _read(root, _RECEIPT)
    return state is None or state.get("state") != "complete"


def advance_business_retirement(home) -> dict:
    """在现有 owner 维护事务内推进一页，切代收据只在归档提交后推进。"""
    root = Path(home.owner_home_dir)
    owner = str(home.owner_id)
    state = _read(root, _RECEIPT)
    if state is not None and state.get("owner_id") != owner:
        raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
    if state is not None and state.get("state") == "complete":
        return state
    if state is None:
        catalog = ("data", "business", "catalog.json")
        data = _read(root, catalog)
        if data is not None:
            if data.get("owner_id", owner) != owner:
                raise PermissionError("BUSINESS_RETIREMENT_OWNER_MISMATCH")
            _archive(root, catalog, data)
        paths = [("data", "business_v13", name + ".json") for name in sorted(_COLLECTIONS)]
        for parts in paths:
            value = _read(root, parts)
            if value is not None:
                _archive(root, parts, value)
        dirs = [list(path.relative_to(root).parts) for path in owner_conversation_roots(home)]
        state = {"schema": "business_retirement.v1", "owner_id": owner, "state": "pending",
                 "stores": dirs, "index": 0, "lane": "threads", "cursor": {}}
    index = state["index"]
    if index < len(state["stores"]):
        parts = tuple(state["stores"][index])
        lane = state["lane"]
        names, cursor, done = directory_page(root, (*parts, lane), state["cursor"], _PAGE_ITEMS,
                                              require_dir_fd=False)
        _archive_page(root, owner, parts, lane, names)
        if done:
            if lane == "threads":
                state.update(lane="session_tasks", cursor={})
            else:
                state.update(index=index + 1, lane="threads", cursor={})
        else:
            state["cursor"] = cursor
    if state["index"] == len(state["stores"]):
        state = {"schema": "business_retirement.v1", "owner_id": owner, "state": "complete",
                 "session_selection": "default", "stores_covered": len(state["stores"])}
    _publish(root, _RECEIPT, state)
    return state
